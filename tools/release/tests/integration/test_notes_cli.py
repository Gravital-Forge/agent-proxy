from collections.abc import Mapping

from git_repo import ASCII_LOCALE, Repo, release_tools

URL = "https://github.com/Gravital-Forge/agent-proxy"
NAME_PATTERN = "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$"


def _notes(
    repo: Repo, tag: str, main: str = "main", env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    return release_tools(
        "notes",
        "--repo-root",
        str(repo.root),
        "--tag",
        tag,
        "--main",
        main,
        "--repo-url",
        URL,
        env=env,
    )


def _released(repo: Repo, tag: str, files: dict[str, str | None]) -> str:
    """Commit files on main, tag the commit, and return its SHA."""
    sha = repo.commit(files)
    repo.tag(tag)
    return sha


def test_three_releases_in_a_row_each_hold_only_their_own_fragments(
    repo: Repo,
) -> None:
    """Every fragment stays in changes/, and the tags around it say who holds it."""
    repo.tag("v0.8.0")
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})
    repo.commit({"changes/b.minor.md": "- B.\n"})
    _released(repo, "v0.9.0", {"changes/c.patch.md": "- C.\n"})
    _released(repo, "v0.9.1", {"changes/d.patch.md": "- D.\n"})

    assert [_notes(repo, tag) for tag in ("v0.8.1", "v0.9.0", "v0.9.1")] == [
        (0, "- A.\n", ""),
        (0, "- B.\n- C.\n", ""),
        (0, "- D.\n", ""),
    ]
    assert repo.changes() == ["a.patch.md", "b.minor.md", "c.patch.md", "d.patch.md"]


def test_a_first_release_after_a_tree_with_no_changes_directory(repo: Repo) -> None:
    """A previous release whose tree holds no changes/ has every fragment pending."""
    repo.tag("v0.10.0")
    _released(repo, "v0.11.0", {"changes/tag.minor.md": "- Release from a tag.\n"})

    assert repo.git("ls-tree", "v0.10.0", "changes/") == ""
    assert _notes(repo, "v0.11.0") == (0, "- Release from a tag.\n", "")


def test_a_re_run_for_an_old_tag_after_a_newer_one_prints_the_same_notes(
    repo: Repo,
) -> None:
    """A newer tag is not reachable from the old one, so it changes nothing."""
    repo.tag("v0.8.0")
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})
    first_run = _notes(repo, "v0.8.1")
    _released(repo, "v0.9.0", {"changes/b.minor.md": "- B.\n"})

    assert first_run == (0, "- A.\n", "")
    assert _notes(repo, "v0.8.1") == first_run


def test_a_tag_on_a_commit_that_never_merged_to_main_is_refused(repo: Repo) -> None:
    """A tag pushed on a branch's commit is no release of main."""
    repo.tag("v0.8.0")
    repo.branch("task/x")
    sha = _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})
    repo.switch("main")

    assert _notes(repo, "v0.8.1") == (
        1,
        "",
        f"the tag v0.8.1 is at {sha}, which is not an ancestor of main\n",
    )


def test_fragments_print_in_first_parent_merge_order(repo: Repo) -> None:
    """Commits on main, a merged branch included, order the bodies as they landed."""
    repo.tag("v0.8.0")
    repo.commit({"changes/b.patch.md": "- B.\n"})
    repo.commit({"changes/c.patch.md": "- C.\n", "changes/a.patch.md": "- A.\n"})
    repo.branch("task/d")
    repo.commit({"changes/d.patch.md": "\n- D.\n  - D two.\n\n"})
    repo.switch("main")
    repo.merge("task/d")
    repo.tag("v0.8.1")

    assert _notes(repo, "v0.8.1") == (0, "- B.\n- A.\n- C.\n- D.\n  - D two.\n", "")


def test_a_relative_link_points_at_the_tag(repo: Repo) -> None:
    """A relative inline link is pointed at the tag's tree; a code span is kept."""
    repo.tag("v0.8.0")
    _released(
        repo,
        "v0.8.1",
        {"changes/a.patch.md": "- The [app](core/app.py#L1), not `[x](x.md)`.\n"},
    )

    assert _notes(repo, "v0.8.1") == (
        0,
        f"- The [app]({URL}/blob/v0.8.1/core/app.py#L1), not `[x](x.md)`.\n",
        "",
    )


def test_annotated_tags_are_read_as_their_commits(repo: Repo) -> None:
    """An annotated tag, the previous release's or the new one's, peels to a commit."""
    repo.git("tag", "--annotate", "--message", "0.8.0", "v0.8.0")
    repo.commit({"changes/a.patch.md": "- A.\n"})
    repo.git("tag", "--annotate", "--message", "0.8.1", "v0.8.1")

    assert _notes(repo, "v0.8.1") == (0, "- A.\n", "")


def test_a_non_ascii_body_prints_under_an_ascii_locale(repo: Repo) -> None:
    """The bodies are read from git as UTF-8, whatever the locale's encoding."""
    repo.tag("v0.8.0")
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- Café → Straße.\n"})

    assert _notes(repo, "v0.8.1", env=ASCII_LOCALE) == (0, "- Café → Straße.\n", "")


def test_a_malformed_tag_is_refused(repo: Repo) -> None:
    """A tag that is not vX.Y.Z with no leading zero exits 1, not 2."""
    assert _notes(repo, "v0.08.1") == (
        1,
        "",
        "'v0.08.1' is not a release tag: it does not match vX.Y.Z\n",
    )


def test_a_tag_git_does_not_hold_is_refused_even_with_a_branch_of_its_name(
    repo: Repo,
) -> None:
    """Only refs/tags/<tag> answers, so a branch named like a tag does not."""
    repo.tag("v0.8.0")
    repo.commit({"changes/a.patch.md": "- A.\n"})
    repo.git("branch", "v0.8.1")

    assert _notes(repo, "v0.8.1") == (1, "", "git holds no tag v0.8.1\n")


def test_a_main_git_cannot_resolve_fails_on_one_line(repo: Repo) -> None:
    """An unknown main ref is git's error on one stderr line, with exit 1."""
    repo.tag("v0.8.0")
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})

    exit_code, out, err = _notes(repo, "v0.8.1", main="origin/main")

    assert (exit_code, out) == (1, "")
    assert err.startswith("git rev-parse --verify origin/main^{commit} exited 128: ")
    assert err.count("\n") == 1


def test_a_tag_with_no_previous_release_is_refused(repo: Repo) -> None:
    """The first tag of a history has nothing to count up from."""
    sha = _released(repo, "v0.1.0", {"changes/a.minor.md": "- A.\n"})

    assert _notes(repo, "v0.1.0") == (
        1,
        "",
        f"no vX.Y.Z tag other than v0.1.0 is reachable from {sha}\n",
    )


def test_a_previous_release_at_1_0_is_refused(repo: Repo) -> None:
    """Going to 1.0 and past it is the operator's step."""
    repo.tag("v1.0.0")
    _released(repo, "v1.0.1", {"changes/a.patch.md": "- A.\n"})

    assert _notes(repo, "v1.0.1") == (
        1,
        "",
        "the previous release v1.0.0 is at or above v1.0.0, "
        "and the release rule holds only below 1.0\n",
    )


def test_no_pending_fragment_is_refused_naming_the_previous_release(
    repo: Repo,
) -> None:
    """A released fragment, even one edited since, is not pending again."""
    repo.tag("v0.8.0")
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})
    _released(repo, "v0.8.2", {"changes/a.patch.md": "- A, edited.\n"})

    assert _notes(repo, "v0.8.2") == (
        1,
        "",
        "no fragment is pending since the previous release v0.8.1\n",
    )


def test_bad_pending_entries_are_refused_on_one_line(repo: Repo) -> None:
    """A bad name, an empty body, and a nested file are each named."""
    repo.tag("v0.8.0")
    _released(
        repo,
        "v0.8.1",
        {
            "changes/Bad.patch.md": "- Bad.\n",
            "changes/empty.patch.md": " \n",
            "changes/sub/x.patch.md": "- Nested.\n",
            "changes/good.patch.md": "- Good.\n",
        },
    )

    assert _notes(repo, "v0.8.1") == (
        1,
        "",
        f"changes/Bad.patch.md: the name does not match {NAME_PATTERN}; "
        "changes/empty.patch.md: the body is empty; "
        f"changes/sub/x.patch.md: the name does not match {NAME_PATTERN}\n",
    )


def test_a_pending_symbolic_link_is_refused(repo: Repo) -> None:
    """A fragment must be a regular file."""
    repo.tag("v0.8.0")
    (repo.root / "changes").mkdir()
    (repo.root / "changes" / "link.patch.md").symlink_to("../README.md")
    _released(repo, "v0.8.1", {})

    assert _notes(repo, "v0.8.1") == (
        1,
        "",
        "changes/link.patch.md: not a regular file\n",
    )


def test_a_bad_fragment_the_previous_release_holds_is_never_read(repo: Repo) -> None:
    """An old fragment that breaks a later rule cannot stop a release."""
    _released(repo, "v0.8.0", {"changes/Old_name.patch.md": ""})
    _released(repo, "v0.8.1", {"changes/a.patch.md": "- A.\n"})

    assert _notes(repo, "v0.8.1") == (0, "- A.\n", "")


def test_a_tag_that_is_not_the_version_the_fragments_call_for_is_refused(
    repo: Repo,
) -> None:
    """The refusal names both versions."""
    repo.tag("v0.8.0")
    _released(repo, "v0.9.0", {"changes/a.patch.md": "- A.\n"})

    assert _notes(repo, "v0.9.0") == (
        1,
        "",
        "the pending fragments call for v0.8.1, not v0.9.0\n",
    )

from git_repo import ASCII_LOCALE, Repo, release_tools

CHANGELOG = "# Changelog\n\n## 0.8.0\n\n- Eight.\n"


def _released(repo: Repo) -> None:
    """Give repo a changelog with 0.8.0 and the tag v0.8.0 at that commit."""
    repo.commit({"CHANGELOG.md": CHANGELOG})
    repo.tag("v0.8.0")


def _assemble(repo: Repo, *from_ref: str) -> tuple[int, str, str]:
    extra = ("--from-ref", *from_ref) if from_ref else ()
    return release_tools("assemble", "--repo-root", str(repo.root), *extra)


def test_fragments_assemble_in_first_parent_merge_order(repo: Repo) -> None:
    """Commits on main, a merged branch included, order the bodies as they landed."""
    _released(repo)
    repo.commit({"changes/b.patch.md": "- B.\n"})
    repo.commit({"changes/c.patch.md": "- C.\n", "changes/a.patch.md": "- A.\n"})
    repo.branch("task/d")
    repo.commit({"changes/d.patch.md": "- D.\n"})
    repo.switch("main")
    repo.merge("task/d")

    assert _assemble(repo) == (0, "assembled v0.8.1\n", "")
    assert repo.read("CHANGELOG.md") == (
        "# Changelog\n\n## 0.8.1\n\n- B.\n- A.\n- C.\n- D.\n\n## 0.8.0\n\n- Eight.\n"
    )
    assert repo.changes() == []


def test_a_name_reused_after_a_release_sorts_by_its_latest_add(repo: Repo) -> None:
    """A fragment name a release deleted, added again later, sorts where it landed."""
    _released(repo)
    repo.commit({"changes/x.patch.md": "- Old X.\n"})
    repo.commit({"changes/x.patch.md": None})
    repo.commit({"changes/y.minor.md": "- Y.\n"})
    repo.commit({"changes/x.patch.md": "- New X.\n"})

    assert _assemble(repo) == (0, "assembled v0.9.0\n", "")
    assert repo.read("CHANGELOG.md").startswith(
        "# Changelog\n\n## 0.9.0\n\n- Y.\n- New X.\n\n## 0.8.0\n"
    )


def test_a_merged_release_not_yet_tagged_is_the_base(repo: Repo) -> None:
    """With 0.9.0 merged but untagged, a patch fragment assembles 0.9.1, not 0.8.1."""
    _released(repo)
    repo.commit(
        {"CHANGELOG.md": "# Changelog\n\n## 0.9.0\n\n- Nine.\n\n## 0.8.0\n\n- Eight.\n"}
    )
    repo.commit({"changes/a.patch.md": "- A.\n"})

    assert _assemble(repo) == (0, "assembled v0.9.1\n", "")
    assert repo.read("CHANGELOG.md").startswith(
        "# Changelog\n\n## 0.9.1\n\n- A.\n\n## 0.9.0\n"
    )


def test_a_non_ascii_fragment_assembles_under_an_ascii_locale(repo: Repo) -> None:
    """The changelog is written as UTF-8, whatever the locale's encoding."""
    _released(repo)
    repo.commit({"changes/a.patch.md": "- Café → Straße.\n"})

    assert release_tools(
        "assemble", "--repo-root", str(repo.root), env=ASCII_LOCALE
    ) == (0, "assembled v0.8.1\n", "")
    assert "## 0.8.1\n\n- Café → Straße.\n" in repo.read("CHANGELOG.md")


def test_no_fragment_is_nothing_to_release(repo: Repo) -> None:
    """With no fragment, assemble changes nothing in the working tree."""
    _released(repo)

    assert _assemble(repo) == (0, "nothing to release\n", "")
    assert repo.git("status", "--porcelain") == ""


def test_a_bad_fragment_fails_and_changes_nothing(repo: Repo) -> None:
    """A fragment with an empty body fails the assembly on one line."""
    _released(repo)
    repo.commit({"changes/a.patch.md": "\n"})

    assert _assemble(repo) == (1, "", "changes/a.patch.md: the body is empty\n")
    assert repo.git("status", "--porcelain") == ""


def test_a_ref_the_release_branch_has_not_merged_is_refused(repo: Repo) -> None:
    """Without a merge of main, main's new fragment would stay and ship again."""
    _released(repo)
    repo.commit({"changes/a.patch.md": "- A.\n"})
    repo.branch("release/next")
    repo.switch("main")
    repo.commit({"changes/b.patch.md": "- B.\n"})
    repo.switch("release/next")

    assert _assemble(repo, "main") == (
        1,
        "",
        "main is not an ancestor of HEAD: merge main first\n",
    )
    assert repo.git("status", "--porcelain") == ""


def test_assembling_from_a_ref_on_the_release_branch_equals_assembling_the_ref(
    repo: Repo,
) -> None:
    """An earlier assembly plus a merge of main, rebuilt from main, matches main's."""
    _released(repo)
    repo.commit({"changes/a.patch.md": "- A.\n"})
    repo.branch("release/next")
    assert _assemble(repo) == (0, "assembled v0.8.1\n", "")
    repo.commit({})
    repo.switch("main")
    repo.commit({"changes/b.minor.md": "- B.\n"})
    repo.switch("release/next")
    repo.merge("main")

    assert _assemble(repo, "main") == (0, "assembled v0.9.0\n", "")
    on_release_branch = (repo.read("CHANGELOG.md"), repo.changes())
    repo.commit({})
    repo.switch("main")
    assert _assemble(repo) == (0, "assembled v0.9.0\n", "")

    assert on_release_branch == (repo.read("CHANGELOG.md"), repo.changes())
    assert on_release_branch == (
        "# Changelog\n\n## 0.9.0\n\n- A.\n- B.\n\n## 0.8.0\n\n- Eight.\n",
        [],
    )

from pathlib import Path

import pytest
from fake_git import FakeGit

from release_tools.assemble import assemble
from release_tools.errors import ReleaseError
from release_tools.version import Version

REF = "origin/main"
LS_TREE = ("ls-tree", "-z", REF, "changes/")
TAGS = ("tag", "--list", "v*")
LOG = (
    "log",
    "--first-parent",
    "--reverse",
    "--no-renames",
    "--diff-filter=A",
    "--format=%H",
    "--name-only",
    REF,
    "--",
    "changes/",
)
SHOW_CHANGELOG = ("cat-file", "blob", f"{REF}:CHANGELOG.md")
IS_ANCESTOR = ("merge-base", "--is-ancestor", REF, "HEAD")
NOT_ANCESTOR = ReleaseError(
    "git merge-base --is-ancestor origin/main HEAD exited 1: no message"
)
REF_CHANGELOG = "# Changelog\n\n## 0.8.0\n\n- Eight.\n"
WORKING_CHANGELOG = "# Changelog\n\n## 0.8.1\n\n- Stale.\n\n## 0.8.0\n\n- Eight.\n"


def _blob(name: str) -> str:
    return f"100644 blob {name}oid\tchanges/{name}\0"


def _cat(name: str) -> tuple[str, ...]:
    return ("cat-file", "blob", f"{REF}:changes/{name}")


def _commit(number: int, *names: str) -> str:
    paths = "".join(f"changes/{name}\n" for name in names)
    return f"{number:040d}\n\n{paths}"


def _git(
    fragments: dict[str, str],
    log: str,
    tags: str = "v0.8.0\n",
    is_ancestor: str | Exception = "",
    changelog: str = REF_CHANGELOG,
) -> FakeGit:
    answers: dict[tuple[str, ...], str | Exception] = {
        LS_TREE: "".join(_blob(name) for name in fragments),
        IS_ANCESTOR: is_ancestor,
        TAGS: tags,
        LOG: log,
        SHOW_CHANGELOG: changelog,
    }
    answers.update({_cat(name): body for name, body in fragments.items()})
    return FakeGit(answers)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A working tree whose CHANGELOG.md differs from the ref's."""
    (tmp_path / "CHANGELOG.md").write_text(WORKING_CHANGELOG)
    (tmp_path / "changes").mkdir()
    return tmp_path


def _changelog(root: Path) -> str:
    return (root / "CHANGELOG.md").read_text()


def _entries(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "changes").iterdir())


def test_no_fragment_is_nothing_to_release(root: Path) -> None:
    """With an empty changes/ at the ref, nothing is read further or written."""
    assert assemble(FakeGit({LS_TREE: "", IS_ANCESTOR: ""}), root, REF) is None
    assert _changelog(root) == WORKING_CHANGELOG


def test_a_ref_head_has_not_merged_is_refused_and_nothing_is_written(
    root: Path,
) -> None:
    """A fragment the branch never merged would stay on the ref after the release."""
    (root / "changes" / "a.patch.md").write_text("- A.\n")
    fragments = {"a.patch.md": "- A.\n", "b.patch.md": "- B.\n"}
    git = _git(
        fragments, _commit(1, "a.patch.md", "b.patch.md"), is_ancestor=NOT_ANCESTOR
    )

    with pytest.raises(ReleaseError) as raised:
        assemble(git, root, REF)

    assert str(raised.value) == (
        "origin/main is not an ancestor of HEAD: merge origin/main first"
    )
    assert (_changelog(root), _entries(root)) == (WORKING_CHANGELOG, ["a.patch.md"])


def test_an_unmerged_ref_is_refused_even_with_nothing_to_release(root: Path) -> None:
    """The refusal does not wait for a fragment."""
    git = FakeGit({LS_TREE: "", IS_ANCESTOR: NOT_ANCESTOR})

    with pytest.raises(ReleaseError, match=r"^origin/main is not an ancestor of HEAD"):
        assemble(git, root, REF)


def test_a_bad_fragment_is_an_error_and_nothing_is_written(root: Path) -> None:
    """Every bad entry of changes/ is one line of the error."""
    git = FakeGit(
        {
            LS_TREE: _blob("Bad.patch.md") + _blob("empty.patch.md"),
            _cat("empty.patch.md"): "\n",
        }
    )

    with pytest.raises(ReleaseError) as raised:
        assemble(git, root, REF)

    assert str(raised.value).splitlines() == [
        "changes/Bad.patch.md: the name does not match "
        "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$",
        "changes/empty.patch.md: the body is empty",
    ]
    assert _changelog(root) == WORKING_CHANGELOG


def test_patch_fragments_assemble_in_merge_order_from_the_ref(root: Path) -> None:
    """The ref's changelog takes the bodies in the order commits added them."""
    fragments = {
        "a.patch.md": "- A.\n",
        "b.patch.md": "\n- B.\n  - B two.\n\n",
        "c.patch.md": "- C.\n",
    }
    log = _commit(1, "b.patch.md") + "\n" + _commit(2, "c.patch.md", "a.patch.md")

    assert assemble(_git(fragments, log), root, REF) == Version(0, 8, 1)
    assert _changelog(root) == (
        "# Changelog\n\n## 0.8.1\n\n- B.\n  - B two.\n- A.\n- C.\n\n"
        "## 0.8.0\n\n- Eight.\n"
    )


def test_one_minor_fragment_makes_a_minor_release(root: Path) -> None:
    """A minor fragment among patches raises the minor and zeroes the patch."""
    fragments = {"a.patch.md": "- A.\n", "b.minor.md": "- B.\n"}
    log = _commit(1, "a.patch.md", "b.minor.md")

    assert assemble(_git(fragments, log, "v0.8.3\n"), root, REF) == Version(0, 9, 0)
    assert _changelog(root).startswith("# Changelog\n\n## 0.9.0\n\n- A.\n- B.\n\n")


def test_a_reused_name_takes_the_place_of_its_latest_add(root: Path) -> None:
    """A name a release deleted and a later branch reused sorts by its last add."""
    fragments = {"x.patch.md": "- New X.\n", "y.patch.md": "- Y.\n"}
    log = "\n".join(
        [_commit(1, "x.patch.md"), _commit(2, "y.patch.md"), _commit(3, "x.patch.md")]
    )

    assemble(_git(fragments, log), root, REF)

    assert "## 0.8.1\n\n- Y.\n- New X.\n\n" in _changelog(root)


def test_a_fragment_no_first_parent_commit_adds_is_an_error(root: Path) -> None:
    """A fragment the log never lists has no merge order."""
    fragments = {"a.patch.md": "- A.\n", "b.patch.md": "- B.\n"}

    with pytest.raises(
        ReleaseError,
        match=r"^changes/b\.patch\.md: no commit on origin/main's first-parent",
    ):
        assemble(_git(fragments, _commit(1, "a.patch.md")), root, REF)
    assert _changelog(root) == WORKING_CHANGELOG


def test_used_fragments_in_the_working_tree_are_deleted(root: Path) -> None:
    """Each used fragment present is deleted; other files in changes/ stay."""
    (root / "changes" / "a.patch.md").write_text("- A.\n")
    (root / "changes" / "local.patch.md").write_text("- Not at the ref.\n")
    fragments = {"a.patch.md": "- A.\n", "b.patch.md": "- B.\n"}
    log = _commit(1, "a.patch.md", "b.patch.md")

    assemble(_git(fragments, log), root, REF)

    assert _entries(root) == ["local.patch.md"]


def test_an_untagged_changelog_version_above_the_newest_tag_is_the_base(
    root: Path,
) -> None:
    """A release merged but not yet tagged still counts, so versions never go back."""
    changelog = "# Changelog\n\n## 0.9.0\n\n- Nine.\n\n## 0.8.0\n\n- Eight.\n"
    git = _git({"a.patch.md": "- A.\n"}, _commit(1, "a.patch.md"), changelog=changelog)

    assert assemble(git, root, REF) == Version(0, 9, 1)
    assert _changelog(root).startswith("# Changelog\n\n## 0.9.1\n\n- A.\n\n## 0.9.0\n")


def test_a_newest_tag_above_the_changelog_version_is_the_base(root: Path) -> None:
    """The higher of the two is the base, whichever holds it."""
    git = _git({"a.patch.md": "- A.\n"}, _commit(1, "a.patch.md"), "v0.8.4\n")

    assert assemble(git, root, REF) == Version(0, 8, 5)


@pytest.mark.parametrize(
    ("tags", "changelog", "message"),
    [
        (
            "v1.0.0\nv0.8.0\n",
            REF_CHANGELOG,
            r"^the newest version v1\.0\.0 is at or above v1\.0\.0",
        ),
        (
            "v0.8.0\n",
            "# Changelog\n\n## 1.0.0\n\n- One.\n",
            r"^the newest version v1\.0\.0 is at or above v1\.0\.0",
        ),
        ("", REF_CHANGELOG, r"^no tag matches"),
        ("v0.8.0\n", "# Changelog\n", r"^CHANGELOG\.md holds no ## X\.Y\.Z heading"),
    ],
)
def test_no_usable_newest_version_is_an_error_and_nothing_is_written(
    root: Path, tags: str, changelog: str, message: str
) -> None:
    """No vX.Y.Z tag, no changelog version, or a base at 1.0 assembles nothing."""
    (root / "changes" / "a.patch.md").write_text("- A.\n")
    git = _git({"a.patch.md": "- A.\n"}, _commit(1, "a.patch.md"), tags, "", changelog)

    with pytest.raises(ReleaseError, match=message):
        assemble(git, root, REF)
    assert (_changelog(root), _entries(root)) == (WORKING_CHANGELOG, ["a.patch.md"])


def test_a_ref_changelog_that_holds_the_version_is_an_error(root: Path) -> None:
    """Assembling a version the ref's changelog already holds is refused."""
    (root / "changes" / "a.patch.md").write_text("- A.\n")
    changelog = "# Changelog\n\n## 0.8.0\n\n- Eight.\n\n## 0.8.1\n\n- Odd.\n"
    git = _git({"a.patch.md": "- A.\n"}, _commit(1, "a.patch.md"), changelog=changelog)

    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md already holds ## 0\.8\.1"):
        assemble(git, root, REF)
    assert (_changelog(root), _entries(root)) == (WORKING_CHANGELOG, ["a.patch.md"])

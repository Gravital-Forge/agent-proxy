import pytest
from fake_git import FakeGit

from release_tools import fragments
from release_tools.errors import ReleaseError
from release_tools.fragments import Fragment, FragmentScan

HEAD = "abc123"
LS_TREE = ("ls-tree", "-z", HEAD, "changes/")


def _blob(path: str, oid: str, mode: str = "100644") -> str:
    return f"{mode} blob {oid}\t{path}\0"


def _cat(path: str) -> tuple[str, ...]:
    return ("cat-file", "blob", f"{HEAD}:{path}")


def test_the_fragment_name_pattern_is_fixed() -> None:
    """The file-name pattern is the one the Plan's constraints give."""
    assert fragments.FRAGMENT_NAME.pattern == r"^[a-z0-9][a-z0-9-]*\.(patch|minor)\.md$"


@pytest.mark.parametrize(
    ("name", "level"),
    [
        ("pr-merge.minor.md", "minor"),
        ("fix-retry.patch.md", "patch"),
        ("0.patch.md", "patch"),
        ("a-b-.minor.md", "minor"),
    ],
)
def test_a_well_named_fragment_parses_with_its_level(name: str, level: str) -> None:
    """A name that matches the pattern gives the level its second part names."""
    assert fragments.parse_fragment(name, "- A change.\n") == Fragment(
        name=name, level=level, body="- A change."
    )


def test_the_body_is_stripped_of_surrounding_whitespace() -> None:
    """The body keeps its inner lines and loses the space around them."""
    fragment = fragments.parse_fragment("x.patch.md", "\n\n- One.\n  - Two.\n\n")

    assert fragment.body == "- One.\n  - Two."


@pytest.mark.parametrize(
    "name",
    [
        "x.major.md",
        "X.patch.md",
        "-x.patch.md",
        "x.patch",
        "x.patch.md.bak",
        "x_y.patch.md",
        ".patch.md",
        "x.md",
        "README.md",
        ".gitkeep",
    ],
)
def test_a_badly_named_fragment_is_refused_naming_the_file(name: str) -> None:
    """A name outside the pattern is refused with the file and the pattern."""
    with pytest.raises(ReleaseError) as refused:
        fragments.parse_fragment(name, "- A change.")

    assert str(refused.value) == (
        f"changes/{name}: the name does not match {fragments.FRAGMENT_NAME.pattern}"
    )


@pytest.mark.parametrize("text", ["", " ", "\n\n", " \t\n "])
def test_an_empty_body_is_refused_naming_the_file(text: str) -> None:
    """A body that is empty once stripped is refused."""
    with pytest.raises(ReleaseError) as refused:
        fragments.parse_fragment("x.patch.md", text)

    assert str(refused.value) == "changes/x.patch.md: the body is empty"


@pytest.mark.parametrize(
    ("path", "fragment"),
    [
        ("changes/x.patch.md", True),
        ("changes/x.minor.md", True),
        ("changes/x.major.md", False),
        ("changes/sub/x.patch.md", False),
        ("other/changes/x.patch.md", False),
        ("x.patch.md", False),
        ("changes", False),
    ],
)
def test_a_fragment_path_is_a_well_named_file_directly_in_changes(
    path: str, fragment: bool
) -> None:
    """Only a well-named file directly inside changes/ is a fragment path."""
    assert fragments.is_fragment_path(path) is fragment


def test_a_fragment_s_path_is_its_name_inside_changes() -> None:
    """The path is the one git names the fragment by, from the repository root."""
    assert Fragment(name="x.patch.md", level="patch", body="- X.").path == (
        "changes/x.patch.md"
    )


def test_read_entries_reads_only_the_entries_it_is_given() -> None:
    """Each (mode, path) entry is read at the ref; nothing else is listed."""
    git = FakeGit(
        {
            _cat("changes/a.minor.md"): "- A.\n",
            _cat("changes/empty.patch.md"): " \n",
        }
    )
    entries = [
        ("100644", "changes/a.minor.md"),
        ("100644", "changes/sub/b.patch.md"),
        ("120000", "changes/link.patch.md"),
        ("160000", "changes/module.patch.md"),
        ("100644", "changes/empty.patch.md"),
    ]

    assert fragments.read_entries(git, HEAD, entries) == FragmentScan(
        fragments=(Fragment(name="a.minor.md", level="minor", body="- A."),),
        errors=(
            "changes/sub/b.patch.md: the name does not match "
            + fragments.FRAGMENT_NAME.pattern,
            "changes/link.patch.md: not a regular file",
            "changes/module.patch.md: not a regular file",
            "changes/empty.patch.md: the body is empty",
        ),
    )


def test_read_fragments_parses_every_file_at_the_ref() -> None:
    """Each blob in changes/ at the ref is read and parsed, in tree order."""
    git = FakeGit(
        {
            LS_TREE: _blob("changes/a.minor.md", "1111")
            + _blob("changes/b.patch.md", "2222", mode="100755"),
            _cat("changes/a.minor.md"): "- A.\n",
            _cat("changes/b.patch.md"): "- B.\n",
        }
    )

    assert fragments.read_fragments(git, HEAD) == FragmentScan(
        fragments=(
            Fragment(name="a.minor.md", level="minor", body="- A."),
            Fragment(name="b.patch.md", level="patch", body="- B."),
        ),
        errors=(),
    )


def test_read_fragments_with_no_changes_directory_finds_nothing() -> None:
    """A ref with no changes/ directory holds no fragment and no error."""
    git = FakeGit({LS_TREE: ""})

    assert fragments.read_fragments(git, HEAD) == FragmentScan(fragments=(), errors=())


def test_a_fragment_git_cannot_read_is_one_error() -> None:
    """A body git fails to give, as when it is not UTF-8, is that entry's error."""
    failure = ReleaseError("git cat-file blob abc123:changes/x.patch.md: not UTF-8")
    git = FakeGit(
        {
            LS_TREE: _blob("changes/x.patch.md", "1111"),
            _cat("changes/x.patch.md"): failure,
        }
    )

    assert fragments.read_fragments(git, HEAD) == FragmentScan(
        fragments=(), errors=(str(failure),)
    )


def test_read_fragments_reports_every_bad_entry() -> None:
    """Every bad entry is one error, and the good ones are still read."""
    git = FakeGit(
        {
            LS_TREE: _blob("changes/.gitkeep", "0000")
            + _blob("changes/empty.patch.md", "1111")
            + _blob("changes/good.patch.md", "2222")
            + "040000 tree 3333\tchanges/nested.patch.md\0"
            + _blob("changes/link.patch.md", "4444", mode="120000")
            + "160000 commit 5555\tchanges/module.patch.md\0",
            _cat("changes/empty.patch.md"): "\n",
            _cat("changes/good.patch.md"): "- Good.",
        }
    )

    assert fragments.read_fragments(git, HEAD) == FragmentScan(
        fragments=(Fragment(name="good.patch.md", level="patch", body="- Good."),),
        errors=(
            "changes/.gitkeep: the name does not match "
            + fragments.FRAGMENT_NAME.pattern,
            "changes/empty.patch.md: the body is empty",
            "changes/nested.patch.md: not a regular file",
            "changes/link.patch.md: not a regular file",
            "changes/module.patch.md: not a regular file",
        ),
    )

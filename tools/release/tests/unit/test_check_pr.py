import pytest
from fake_git import FakeGit

from release_tools import check_pr
from release_tools.check_pr import Change, Failed, Passed
from release_tools.errors import ReleaseError
from release_tools.fragments import Fragment, FragmentScan

BASE = "base1"
HEAD = "head1"
DIFF = ("diff", "--no-renames", "--name-status", "-z", f"{BASE}...{HEAD}")
LS_TREE = ("ls-tree", "-z", HEAD, "changes/")
FEATURE = "task/feature"
NO_LABELS: frozenset[str] = frozenset()
NO_RELEASE = frozenset({"no-release"})
CLEAN = FragmentScan(fragments=(), errors=())
FRAGMENT = Fragment(name="feature.patch.md", level="patch", body="- A change.")
WITH_FRAGMENT = FragmentScan(fragments=(FRAGMENT,), errors=())
BAD_ENTRY = "changes/x.major.md: the name does not match the pattern"
BAD_SCAN = FragmentScan(fragments=(), errors=(BAD_ENTRY,))
SHIPPED_ERROR = (
    "core/agent-proxy/x.py is a shipped path, so the pull request adds a fragment "
    "to changes/ or carries the no-release label"
)
CHANGELOG_ERROR = "CHANGELOG.md changes only on a release/ branch"


def _changes(*pairs: str) -> tuple[Change, ...]:
    return tuple(Change(status=pair[0], path=pair[2:]) for pair in pairs)


def test_read_changes_parses_the_name_status_diff() -> None:
    """Each status and path of the three-dot diff becomes one change, in order."""
    git = FakeGit({DIFF: "A\0changes/x.patch.md\0M\0core/a b.py\0D\0plugins/old\0"})

    assert check_pr.read_changes(git, BASE, HEAD) == _changes(
        "A changes/x.patch.md", "M core/a b.py", "D plugins/old"
    )


def test_read_changes_of_an_empty_diff_is_empty() -> None:
    """A diff with no changed path gives no change."""
    assert check_pr.read_changes(FakeGit({DIFF: ""}), BASE, HEAD) == ()


@pytest.mark.parametrize("branch", ["release/next", "release/0.9.0"])
def test_a_release_branch_passes_whatever_it_changes(branch: str) -> None:
    """A release/ branch may change the changelog and shipped paths freely."""
    changes = _changes("M CHANGELOG.md", "M core/agent-proxy/x.py", "D changes/a.md")

    assert check_pr.judge(changes, CLEAN, branch, NO_LABELS) == Passed(
        check_pr.RELEASE_BRANCH_REASON
    )


def test_a_release_branch_still_fails_a_bad_fragment() -> None:
    """The fragment rules hold on a release/ branch."""
    assert check_pr.judge((), BAD_SCAN, "release/next", NO_LABELS) == Failed(
        (BAD_ENTRY,)
    )


@pytest.mark.parametrize("branch", ["releases/next", "task/release/x", "release"])
def test_only_a_release_prefix_makes_a_release_branch(branch: str) -> None:
    """A branch is a release branch only when its name starts with release/."""
    changes = _changes("M CHANGELOG.md")

    assert check_pr.judge(changes, CLEAN, branch, NO_LABELS) == Failed(
        (CHANGELOG_ERROR,)
    )


def test_a_changelog_change_outside_a_release_branch_fails() -> None:
    """CHANGELOG.md changes only on a release/ branch, whatever else holds."""
    changes = _changes("A changes/feature.patch.md", "M CHANGELOG.md")

    assert check_pr.judge(changes, WITH_FRAGMENT, FEATURE, NO_RELEASE) == Failed(
        (CHANGELOG_ERROR,)
    )


@pytest.mark.parametrize(
    "change",
    ["M core/agent-proxy/x.py", "A core/agent-proxy/x.py", "D core/agent-proxy/x.py"],
)
def test_a_shipped_change_with_no_fragment_fails(change: str) -> None:
    """Changing, adding, or deleting a shipped path needs a fragment or the label."""
    changes = _changes("M README.md", change, "M plugins/git/y.py")

    assert check_pr.judge(changes, CLEAN, FEATURE, NO_LABELS) == Failed(
        (SHIPPED_ERROR,)
    )


@pytest.mark.parametrize("change", ["M changes/old.patch.md", "D changes/old.patch.md"])
def test_a_fragment_that_is_not_added_does_not_count(change: str) -> None:
    """Only an added fragment satisfies the shipped-path rule."""
    changes = _changes("M core/agent-proxy/x.py", change)

    assert check_pr.judge(changes, CLEAN, FEATURE, NO_LABELS) == Failed(
        (SHIPPED_ERROR,)
    )


def test_every_error_is_reported() -> None:
    """Bad fragments, the changelog, and the shipped rule each add one error."""
    changes = _changes("M CHANGELOG.md", "M core/agent-proxy/x.py")

    assert check_pr.judge(changes, BAD_SCAN, FEATURE, NO_LABELS) == Failed(
        (BAD_ENTRY, CHANGELOG_ERROR, SHIPPED_ERROR)
    )


def test_an_added_fragment_passes_a_shipped_change() -> None:
    """A shipped change with an added fragment passes, naming the fragment rule."""
    changes = _changes("M core/agent-proxy/x.py", "A changes/feature.patch.md")

    assert check_pr.judge(changes, WITH_FRAGMENT, FEATURE, NO_LABELS) == Passed(
        check_pr.FRAGMENT_ADDED_REASON
    )


def test_an_added_fragment_wins_over_the_label() -> None:
    """With a fragment and the label both present, the fragment is the reason."""
    changes = _changes("M core/agent-proxy/x.py", "A changes/feature.patch.md")

    assert check_pr.judge(changes, WITH_FRAGMENT, FEATURE, NO_RELEASE) == Passed(
        check_pr.FRAGMENT_ADDED_REASON
    )


def test_an_added_fragment_with_no_shipped_change_names_the_fragment() -> None:
    """A fragment added beside no shipped change still passes on the fragment."""
    changes = _changes("A changes/feature.patch.md")

    assert check_pr.judge(changes, WITH_FRAGMENT, FEATURE, NO_LABELS) == Passed(
        check_pr.FRAGMENT_ADDED_REASON
    )


@pytest.mark.parametrize(
    "labels",
    [NO_RELEASE, frozenset({"dependencies", "no-release"})],
)
def test_the_no_release_label_passes_a_shipped_change(labels: frozenset[str]) -> None:
    """The no-release label lets a shipped change through with no fragment."""
    changes = _changes("M plugins/git/y.py")

    assert check_pr.judge(changes, CLEAN, FEATURE, labels) == Passed(
        check_pr.NO_RELEASE_LABEL_REASON
    )


def test_the_label_wins_over_no_shipped_change() -> None:
    """With the label and no shipped change, the label is the reason."""
    changes = _changes("M README.md")

    assert check_pr.judge(changes, CLEAN, FEATURE, NO_RELEASE) == Passed(
        check_pr.NO_RELEASE_LABEL_REASON
    )


@pytest.mark.parametrize(
    "change",
    ["M README.md", "M docs/core/x.md", "M tools/release/x.py", "M .github/core"],
)
def test_a_change_outside_the_shipped_paths_passes(change: str) -> None:
    """A path outside core/ and plugins/ ships nothing and needs no fragment."""
    assert check_pr.judge(_changes(change), CLEAN, FEATURE, NO_LABELS) == Passed(
        check_pr.NOTHING_SHIPPED_REASON
    )


def test_an_empty_pull_request_passes_with_nothing_shipped() -> None:
    """A diff with no change passes on the last rule."""
    assert check_pr.judge((), CLEAN, FEATURE, NO_LABELS) == Passed(
        check_pr.NOTHING_SHIPPED_REASON
    )


def test_a_bad_fragment_fails_a_pull_request_that_otherwise_passes() -> None:
    """A bad entry in changes/ fails a pull request with no other problem."""
    assert check_pr.judge(_changes("M README.md"), BAD_SCAN, FEATURE, NO_LABELS) == (
        Failed((BAD_ENTRY,))
    )


def test_check_pr_judges_the_diff_and_the_fragments_at_head() -> None:
    """check_pr reads the diff and the head's changes/ through git, then judges."""
    git = FakeGit(
        {
            DIFF: "M\0core/agent-proxy/x.py\0A\0changes/feature.patch.md\0",
            LS_TREE: "100644 blob 1111\tchanges/feature.patch.md\0",
            ("cat-file", "blob", f"{HEAD}:changes/feature.patch.md"): "- A change.\n",
        }
    )

    verdict = check_pr.check_pr(git, BASE, HEAD, FEATURE, NO_LABELS)

    assert verdict == Passed(check_pr.FRAGMENT_ADDED_REASON)


def _exists(path: str) -> tuple[str, ...]:
    return ("cat-file", "-e", f"{HEAD}:{path}")


def _missing(path: str) -> ReleaseError:
    return ReleaseError(f"git cat-file -e {HEAD}:{path} exited 128: fatal: no path")


def test_broken_links_names_each_relative_target_head_does_not_hold() -> None:
    """Each target is checked without its anchor; absolute targets are not."""
    linked = Fragment(
        name="linked.patch.md",
        level="patch",
        body="- [a](docs/a.md#part), [b](<docs/b c.md>), [c](docs/), and "
        "[d](https://x.example/d), [e](core/e.py#L1).",
    )
    git = FakeGit(
        {
            _exists("docs/a.md"): "",
            _exists("docs/b c.md"): _missing("docs/b c.md"),
            _exists("docs/"): "",
            _exists("core/e.py"): _missing("core/e.py"),
        }
    )

    assert check_pr.broken_links(git, HEAD, (FRAGMENT, linked)) == (
        "changes/linked.patch.md: the link docs/b c.md names no file or directory "
        "at head1",
        "changes/linked.patch.md: the link core/e.py#L1 names no file or directory "
        "at head1",
    )


@pytest.mark.parametrize("branch", [FEATURE, "release/next"])
def test_check_pr_fails_a_broken_link_on_every_branch(branch: str) -> None:
    """The link rule is a fragment rule, so it holds on a release/ branch too."""
    git = FakeGit(
        {
            DIFF: "A\0changes/feature.patch.md\0",
            LS_TREE: "100644 blob 1111\tchanges/feature.patch.md\0",
            ("cat-file", "blob", f"{HEAD}:changes/feature.patch.md"): "- [a](a.md).\n",
            _exists("a.md"): _missing("a.md"),
        }
    )

    assert check_pr.check_pr(git, BASE, HEAD, branch, NO_LABELS) == Failed(
        ("changes/feature.patch.md: the link a.md names no file or directory at head1",)
    )

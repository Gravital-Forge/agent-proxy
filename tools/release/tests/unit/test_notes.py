import pytest
from fake_git import FakeGit

from release_tools.errors import ReleaseError
from release_tools.fragments import Fragment
from release_tools.notes import in_merge_order, release_notes

URL = "https://github.com/Gravital-Forge/agent-proxy"
TAG = "v0.8.1"
MAIN = "origin/main"
COMMIT = "c" * 40
MAIN_SHA = "m" * 40
NAME_PATTERN = "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$"


def _resolve_tag(tag: str) -> tuple[str, ...]:
    return ("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")


RESOLVE_MAIN = ("rev-parse", "--verify", f"{MAIN}^{{commit}}")
IS_ANCESTOR = ("merge-base", "--is-ancestor", COMMIT, MAIN_SHA)
MERGED_TAGS = ("tag", "--list", "v*", "--merged", COMMIT)


def _diff(previous: str) -> tuple[str, ...]:
    return (
        "diff",
        "--no-renames",
        "--diff-filter=A",
        "--raw",
        "-z",
        f"refs/tags/{previous}",
        COMMIT,
        "--",
        "changes/",
    )


def _log(revisions: str) -> tuple[str, ...]:
    return (
        "log",
        "--first-parent",
        "--reverse",
        "--no-renames",
        "--diff-filter=A",
        "--format=%H",
        "--name-only",
        revisions,
        "--",
        "changes/",
    )


def _added(path: str, mode: str = "100644") -> str:
    return f":000000 {mode} {'0' * 7} {'1' * 7} A\0{path}\0"


def _commit(number: int, *names: str) -> str:
    paths = "".join(f"changes/{name}\n" for name in names)
    return f"{number:040d}\n\n{paths}"


def _git(
    fragments: dict[str, str],
    log: str = "",
    *,
    tag: str = TAG,
    tags: str = f"v0.7.0\nv0.8.0\n{TAG}\n",
    previous: str = "v0.8.0",
    diff: str | None = None,
    resolve_tag: str | Exception = f"{COMMIT}\n",
    resolve_main: str | Exception = f"{MAIN_SHA}\n",
    is_ancestor: str | Exception = "",
) -> FakeGit:
    """Answer each call of a notes run for tag at COMMIT, one release past previous.

    The diff adds each of fragments, as regular files, unless diff gives its
    output.
    """
    answers: dict[tuple[str, ...], str | Exception] = {
        _resolve_tag(tag): resolve_tag,
        RESOLVE_MAIN: resolve_main,
        IS_ANCESTOR: is_ancestor,
        MERGED_TAGS: tags,
        _diff(previous): (
            "".join(_added(f"changes/{name}") for name in fragments)
            if diff is None
            else diff
        ),
        _log(f"refs/tags/{previous}..{COMMIT}"): log,
    }
    for name, body in fragments.items():
        answers["cat-file", "blob", f"{COMMIT}:changes/{name}"] = body
    return FakeGit(answers)


def _refusal(git: FakeGit, tag: str = TAG) -> str:
    with pytest.raises(ReleaseError) as refused:
        release_notes(git, tag, MAIN, URL)
    return str(refused.value)


def test_the_notes_are_the_pending_bodies_in_merge_order() -> None:
    """Each body is stripped, and one newline joins them in the order they landed."""
    fragments = {
        "a.patch.md": "- A.\n",
        "b.patch.md": "\n- B.\n  - B two.\n\n",
        "c.patch.md": "- C.\n",
    }
    log = _commit(1, "b.patch.md") + "\n" + _commit(2, "c.patch.md", "a.patch.md")

    assert release_notes(_git(fragments, log), TAG, MAIN, URL) == (
        "- B.\n  - B two.\n- A.\n- C."
    )


def test_a_relative_link_points_at_the_tag() -> None:
    """A relative inline link moves to the tag's tree; an absolute one stays."""
    fragments = {"a.patch.md": "- [x](plugins/x/README.md#a), [y](https://y.example)"}
    git = _git(fragments, _commit(1, "a.patch.md"))

    assert release_notes(git, TAG, MAIN, URL) == (
        f"- [x]({URL}/blob/{TAG}/plugins/x/README.md#a), [y](https://y.example)"
    )


def test_a_minor_fragment_calls_for_the_next_minor() -> None:
    """One minor fragment among patches makes the release v0.9.0."""
    fragments = {"a.patch.md": "- A.\n", "b.minor.md": "- B.\n"}
    git = _git(
        fragments,
        _commit(1, "a.patch.md", "b.minor.md"),
        tag="v0.9.0",
        tags="v0.8.0\nv0.9.0\n",
    )

    assert release_notes(git, "v0.9.0", MAIN, URL) == "- A.\n- B."


@pytest.mark.parametrize("tag", ["0.8.1", "v0.8", "v0.08.1", "v0.8.1-rc1", "latest"])
def test_a_malformed_tag_is_refused_before_git_runs(tag: str) -> None:
    """A tag that is not vX.Y.Z is refused with no git call at all."""
    assert _refusal(FakeGit({}), tag) == (
        f"{tag!r} is not a release tag: it does not match vX.Y.Z"
    )


def test_a_tag_git_does_not_hold_is_refused() -> None:
    """The tag is read as refs/tags/<tag>, and a missing one names itself."""
    missing = ReleaseError("git rev-parse --verify --quiet ... exited 1: no message")

    assert _refusal(_git({}, resolve_tag=missing)) == f"git holds no tag {TAG}"


def test_a_main_git_cannot_resolve_fails_with_git_s_reason() -> None:
    """A main ref that names no commit is git's error, not a refusal of the tag."""
    failure = ReleaseError("git rev-parse --verify origin/main^{commit} exited 128")

    assert _refusal(_git({}, resolve_main=failure)) == str(failure)


def test_a_tag_whose_commit_is_not_on_main_is_refused() -> None:
    """A commit that never merged to main is no release."""
    not_ancestor = ReleaseError("git merge-base --is-ancestor ... exited 1")

    assert _refusal(_git({}, is_ancestor=not_ancestor)) == (
        f"the tag {TAG} is at {COMMIT}, which is not an ancestor of {MAIN}"
    )


def test_a_tag_with_no_previous_release_is_refused() -> None:
    """With no other vX.Y.Z tag reachable, the rule has nothing to count from."""
    assert _refusal(_git({}, tags=f"{TAG}\nvnext\n")) == (
        f"no vX.Y.Z tag other than {TAG} is reachable from {COMMIT}"
    )


def test_a_previous_release_at_1_0_is_refused() -> None:
    """Going to 1.0 is the operator's step, so the rule holds only below it."""
    git = _git({"a.patch.md": "- A.\n"}, tags=f"v1.0.0\n{TAG}\n", previous="v1.0.0")

    assert _refusal(git) == (
        "the previous release v1.0.0 is at or above v1.0.0, "
        "and the release rule holds only below 1.0"
    )


def test_no_pending_fragment_is_no_release() -> None:
    """With nothing added to changes/ since the previous release, the tag is refused."""
    assert _refusal(_git({})) == (
        "no fragment is pending since the previous release v0.8.0"
    )


def test_a_bad_pending_entry_is_refused_on_one_line() -> None:
    """Every bad entry is named, and the names share one line."""
    diff = (
        _added("changes/Bad.patch.md")
        + _added("changes/link.patch.md", mode="120000")
        + _added("changes/module.patch.md", mode="160000")
        + _added("changes/empty.patch.md")
        + _added("changes/sub/x.patch.md")
    )
    git = _git({"empty.patch.md": "\n"}, diff=diff)

    message = _refusal(git)

    assert "\n" not in message
    assert message.split("; ") == [
        f"changes/Bad.patch.md: the name does not match {NAME_PATTERN}",
        "changes/link.patch.md: not a regular file",
        "changes/module.patch.md: not a regular file",
        "changes/empty.patch.md: the body is empty",
        f"changes/sub/x.patch.md: the name does not match {NAME_PATTERN}",
    ]


@pytest.mark.parametrize(
    ("fragments", "expected"),
    [
        ({"a.patch.md": "- A.\n"}, "v0.8.1"),
        ({"a.minor.md": "- A.\n"}, "v0.9.0"),
    ],
)
def test_a_tag_that_is_not_the_version_the_fragments_call_for_is_refused(
    fragments: dict[str, str], expected: str
) -> None:
    """The refusal names the tag and the version the rule gives."""
    tag = "v0.10.0"
    git = _git(fragments, tag=tag, tags=f"v0.8.0\n{tag}\n")

    assert _refusal(git, tag) == (
        f"the pending fragments call for {expected}, not {tag}"
    )


REVISIONS = f"refs/tags/v0.8.0..{COMMIT}"


def _fragment(name: str) -> Fragment:
    return Fragment(name=name, level="patch", body=f"- {name}")


def test_a_reused_name_takes_the_place_of_its_latest_add() -> None:
    """A name deleted and added again in the range sorts by its last add."""
    log = "\n".join(
        [_commit(1, "x.patch.md"), _commit(2, "y.patch.md"), _commit(3, "x.patch.md")]
    )
    x, y = _fragment("x.patch.md"), _fragment("y.patch.md")

    assert in_merge_order(FakeGit({_log(REVISIONS): log}), REVISIONS, (x, y)) == [y, x]


def test_a_fragment_no_first_parent_commit_adds_is_an_error() -> None:
    """A fragment the log never lists has no merge order."""
    fragments = (_fragment("a.patch.md"), _fragment("b.patch.md"))
    git = FakeGit({_log(REVISIONS): _commit(1, "a.patch.md")})

    with pytest.raises(ReleaseError) as refused:
        in_merge_order(git, REVISIONS, fragments)

    assert str(refused.value) == (
        f"changes/b.patch.md: no first-parent commit of {REVISIONS} adds it"
    )

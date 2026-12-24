from pathlib import Path

import pytest
from fake_git import FakeGit

from release_tools import cli

BASE = "base1"
HEAD = "head1"
DIFF = ("diff", "--no-renames", "--name-status", "-z", f"{BASE}...{HEAD}")
LS_TREE = ("ls-tree", "-z", HEAD, "changes/")
URL = "https://github.com/Gravital-Forge/agent-proxy"
COMMIT = "c" * 40
MAIN_SHA = "m" * 40


def _check_pr_args(labels: str = "") -> list[str]:
    return [
        "check-pr",
        *("--repo-root", "/repo"),
        *("--base", BASE),
        *("--head", HEAD),
        *("--labels", labels),
    ]


def _notes_args(tag: str = "v0.8.1") -> list[str]:
    return [
        "notes",
        *("--repo-root", "/repo"),
        *("--tag", tag),
        *("--main", "main"),
        *("--repo-url", URL),
    ]


def _use_git(monkeypatch: pytest.MonkeyPatch, git: FakeGit) -> list[Path]:
    """Make the CLI run git through git, and record the roots it asks for."""
    roots: list[Path] = []

    def repository(root: Path) -> FakeGit:
        roots.append(root)
        return git

    monkeypatch.setattr(cli, "repository", repository)
    return roots


@pytest.mark.parametrize(
    ("labels", "line"),
    [
        ("", "ok: no shipped path changed\n"),
        ("no-release", "ok: the no-release label is set\n"),
        ("dependencies,no-release", "ok: the no-release label is set\n"),
        (" dependencies , no-release ,", "ok: the no-release label is set\n"),
        ("no-release-later", "ok: no shipped path changed\n"),
    ],
)
def test_check_pr_prints_one_ok_line_and_exits_0(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    labels: str,
    line: str,
) -> None:
    """A passing pull request prints ok and its reason; labels split on commas."""
    roots = _use_git(monkeypatch, FakeGit({DIFF: "M\0README.md\0", LS_TREE: ""}))

    exit_code = cli.main(_check_pr_args(labels=labels))

    assert (exit_code, capsys.readouterr()) == (0, (line, ""))
    assert roots == [Path("/repo")]


def test_check_pr_prints_each_error_on_stderr_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing pull request prints one stderr line per error and nothing else."""
    git = FakeGit(
        {
            DIFF: "M\0core/agent-proxy/x.py\0",
            LS_TREE: "100644 blob 1111\tchanges/.gitkeep\0",
        }
    )
    _use_git(monkeypatch, git)

    exit_code = cli.main(_check_pr_args())

    assert exit_code == 1
    assert capsys.readouterr() == (
        "",
        "changes/.gitkeep: the name does not match "
        "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$\n"
        "core/agent-proxy/x.py is a shipped path, so the pull request adds a "
        "fragment to changes/ or carries the no-release label\n",
    )


def test_a_git_failure_is_one_line_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository root git cannot use fails with git's reason on one line."""
    exit_code = cli.main([*_check_pr_args()[:2], str(tmp_path), *_check_pr_args()[3:]])

    out, err = capsys.readouterr()
    assert (exit_code, out) == (1, "")
    assert err.startswith(f"git diff --no-renames --name-status -z {BASE}...{HEAD} ")
    assert err.count("\n") == 1


def _notes_git(tags: str) -> FakeGit:
    """Answer a notes run for v0.8.1 at COMMIT, with one patch fragment pending."""
    return FakeGit(
        {
            ("rev-parse", "--verify", "--quiet", "refs/tags/v0.8.1^{commit}"): (
                f"{COMMIT}\n"
            ),
            ("rev-parse", "--verify", "main^{commit}"): f"{MAIN_SHA}\n",
            ("merge-base", "--is-ancestor", COMMIT, MAIN_SHA): "",
            ("tag", "--list", "v*", "--merged", COMMIT): tags,
            (
                "diff",
                "--no-renames",
                "--diff-filter=A",
                "--raw",
                "-z",
                "refs/tags/v0.8.0",
                COMMIT,
                "--",
                "changes/",
            ): ":000000 100644 0000000 1111111 A\0changes/a.patch.md\0",
            ("cat-file", "blob", f"{COMMIT}:changes/a.patch.md"): "- The [x](x.md).\n",
            (
                "log",
                "--first-parent",
                "--reverse",
                "--no-renames",
                "--diff-filter=A",
                "--format=%H",
                "--name-only",
                f"refs/tags/v0.8.0..{COMMIT}",
                "--",
                "changes/",
            ): f"{'1' * 40}\n\nchanges/a.patch.md\n",
        }
    )


def test_notes_prints_the_notes_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The notes go to stdout, links pointed at the tag."""
    roots = _use_git(monkeypatch, _notes_git("v0.8.0\nv0.8.1\n"))

    exit_code = cli.main(_notes_args())

    assert (exit_code, capsys.readouterr()) == (
        0,
        (f"- The [x]({URL}/blob/v0.8.1/x.md).\n", ""),
    )
    assert roots == [Path("/repo")]


def test_a_refused_tag_prints_one_line_and_nothing_on_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tag the release rule refuses exits 1 with its reason on stderr."""
    _use_git(monkeypatch, _notes_git("v0.8.1\n"))

    exit_code = cli.main(_notes_args())

    assert (exit_code, capsys.readouterr()) == (
        1,
        ("", f"no vX.Y.Z tag other than v0.8.1 is reachable from {COMMIT}\n"),
    )


@pytest.mark.parametrize("tag", ["0.8.1", "v0.8", "v0.08.1"])
def test_a_malformed_tag_exits_1_not_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tag: str
) -> None:
    """The command parses the tag itself, so a bad tag is a refusal, not usage."""
    _use_git(monkeypatch, FakeGit({}))

    exit_code = cli.main(_notes_args(tag))

    assert (exit_code, capsys.readouterr()) == (
        1,
        ("", f"{tag!r} is not a release tag: it does not match vX.Y.Z\n"),
    )


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["publish"],
        ["check-pr"],
        _check_pr_args()[:-2],
        [*_check_pr_args(), "--extra"],
        [*_check_pr_args(), "--branch", "task/x"],
        ["notes"],
        _notes_args()[:-2],
        ["notes", "--repo-root", "/repo", "--tag", "v0.8.1", "--repo-url", URL],
        ["notes", "--repo-root", "/repo", "--version", "0.8.1", "--repo-url", URL],
    ],
)
def test_a_usage_error_is_one_line_and_exits_2(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """Bad arguments print one line on stderr and exit 2."""
    with pytest.raises(SystemExit) as exited:
        cli.main(argv)

    out, err = capsys.readouterr()
    assert (exited.value.code, out) == (2, "")
    assert err.startswith("release_tools")
    assert err.count("\n") == 1

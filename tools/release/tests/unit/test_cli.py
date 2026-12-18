from pathlib import Path

import pytest
from fake_git import FakeGit

from release_tools import cli

BASE = "base1"
HEAD = "head1"
DIFF = ("diff", "--no-renames", "--name-status", "-z", f"{BASE}...{HEAD}")
LS_TREE = ("ls-tree", "-z", HEAD, "changes/")


def _check_pr_args(branch: str = "task/x", labels: str = "") -> list[str]:
    return [
        "check-pr",
        "--repo-root",
        "/repo",
        "--base",
        BASE,
        "--head",
        HEAD,
        "--branch",
        branch,
        "--labels",
        labels,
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
            DIFF: "M\0CHANGELOG.md\0M\0core/agent-proxy/x.py\0",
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
        "CHANGELOG.md changes only on a release/ branch\n"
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


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["publish"],
        ["check-pr"],
        _check_pr_args()[:-2],
        [*_check_pr_args(), "--extra"],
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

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


def _ls_tree(ref: str) -> tuple[str, ...]:
    return ("ls-tree", "-z", ref, "changes/")


def test_assemble_reads_head_by_default_and_may_find_nothing_to_release(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With no fragment at HEAD, assemble prints nothing to release and exits 0."""
    git = FakeGit(
        {_ls_tree("HEAD"): "", ("merge-base", "--is-ancestor", "HEAD", "HEAD"): ""}
    )
    roots = _use_git(monkeypatch, git)

    exit_code = cli.main(["assemble", "--repo-root", "/repo"])

    assert (exit_code, capsys.readouterr()) == (0, ("nothing to release\n", ""))
    assert roots == [Path("/repo")]


def test_assemble_from_a_ref_prints_the_assembled_tag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """--from-ref names the ref every input is read from."""
    ref = "origin/main"
    log = (
        "log",
        "--first-parent",
        "--reverse",
        "--no-renames",
        "--diff-filter=A",
        "--format=%H",
        "--name-only",
        ref,
        "--",
        "changes/",
    )
    git = FakeGit(
        {
            _ls_tree(ref): "100644 blob 1111\tchanges/a.minor.md\0",
            ("merge-base", "--is-ancestor", ref, "HEAD"): "",
            ("cat-file", "blob", f"{ref}:changes/a.minor.md"): "- A.\n",
            ("tag", "--list", "v*"): "v0.8.0\n",
            log: f"{'1' * 40}\n\nchanges/a.minor.md\n",
            ("cat-file", "blob", f"{ref}:CHANGELOG.md"): "## 0.8.0\n",
        }
    )
    _use_git(monkeypatch, git)

    exit_code = cli.main(["assemble", "--repo-root", str(tmp_path), "--from-ref", ref])

    assert (exit_code, capsys.readouterr()) == (0, ("assembled v0.9.0\n", ""))
    assert (tmp_path / "CHANGELOG.md").read_text() == "## 0.9.0\n\n- A.\n\n## 0.8.0\n"


def test_assemble_prints_each_bad_fragment_on_its_own_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every bad entry of changes/ is one stderr line, and the exit is 1."""
    listing = "100644 blob 1\tchanges/A.patch.md\x00100644 blob 2\tchanges/b.md\x00"
    _use_git(monkeypatch, FakeGit({_ls_tree("HEAD"): listing}))

    exit_code = cli.main(["assemble", "--repo-root", "/repo"])

    out, err = capsys.readouterr()
    assert (exit_code, out) == (1, "")
    assert [line.split(":")[0] for line in err.splitlines()] == [
        "changes/A.patch.md",
        "changes/b.md",
    ]


PLAN_LOG = ("log", "--first-parent", "-1", "--format=%H", "sha1", "--", "CHANGELOG.md")
TARGET = "f" * 40


def _plan_git(tags: str = "") -> FakeGit:
    return FakeGit(
        {
            PLAN_LOG: f"{TARGET}\n",
            ("cat-file", "blob", f"{TARGET}:CHANGELOG.md"): "## 0.9.0\n\n- Nine.\n",
            ("tag", "--list", "v0.9.0"): tags,
            ("tag", "--list", "v*"): "v0.8.0\n",
        }
    )


def _plan_args(releases: Path) -> list[str]:
    return [
        "publish-plan",
        "--repo-root",
        "/repo",
        "--ref",
        "sha1",
        "--releases",
        str(releases),
    ]


@pytest.mark.parametrize(
    ("listed", "line"),
    [
        ("v0.8.0\n", f"publish 0.9.0 {TARGET}\n"),
        ("", f"publish 0.9.0 {TARGET}\n"),
        ("v0.8.0\nv0.9.0\n", "skip v0.9.0\n"),
        ("\n  v0.9.0  \n\n", "skip v0.9.0\n"),
    ],
)
def test_publish_plan_prints_its_one_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    listed: str,
    line: str,
) -> None:
    """The releases file lists one tag a line; the plan prints skip or publish."""
    (tmp_path / "releases").write_text(listed)
    _use_git(monkeypatch, _plan_git())

    exit_code = cli.main(_plan_args(tmp_path / "releases"))

    assert (exit_code, capsys.readouterr()) == (0, (line, ""))


def test_publish_plan_refuses_a_tag_with_no_release(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A tag something else made is one stderr line and exit 1."""
    (tmp_path / "releases").write_text("v0.8.0\n")
    _use_git(monkeypatch, _plan_git(tags="v0.9.0\n"))

    exit_code = cli.main(_plan_args(tmp_path / "releases"))

    out, err = capsys.readouterr()
    assert (exit_code, out) == (1, "")
    assert err.startswith("the tag v0.9.0 exists with no release")
    assert err.count("\n") == 1


def test_publish_plan_with_no_releases_file_is_one_line_and_exits_1(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A releases file that cannot be read names itself on one line."""
    exit_code = cli.main(_plan_args(tmp_path / "missing"))

    out, err = capsys.readouterr()
    assert (exit_code, out) == (1, "")
    assert err.startswith(f"{tmp_path / 'missing'}: ")
    assert err.count("\n") == 1


URL = "https://github.com/Gravital-Forge/agent-proxy"


def _notes(root: Path, version: str = "0.8.0") -> int:
    return cli.main(
        ["notes", "--repo-root", str(root), "--version", version, "--repo-url", URL]
    )


def test_notes_prints_the_entry_with_links_at_the_tag(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The notes come from the working tree's changelog, relative links rewritten."""
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## 0.8.0\n\n- The [x](plugins/x/README.md#a) plugin.\n\n"
        "## 0.7.0\n\n- Old.\n"
    )

    exit_code = _notes(tmp_path)

    assert (exit_code, capsys.readouterr()) == (
        0,
        (f"- The [x]({URL}/blob/v0.8.0/plugins/x/README.md#a) plugin.\n", ""),
    )


@pytest.mark.parametrize(
    ("changelog", "message"),
    [
        (None, "{root}/CHANGELOG.md: "),
        (b"## 0.8.0\n\n- Caf\xe9.\n", "{root}/CHANGELOG.md: the file is not UTF-8"),
        (b"## 0.7.0\n\n- Old.\n", "CHANGELOG.md holds no ## 0.8.0 entry"),
    ],
)
def test_notes_with_no_entry_to_print_is_one_line_and_exits_1(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    changelog: bytes | None,
    message: str,
) -> None:
    """A missing or non-UTF-8 changelog, or a version with no entry, is one line."""
    if changelog is not None:
        (tmp_path / "CHANGELOG.md").write_bytes(changelog)

    exit_code = _notes(tmp_path)

    out, err = capsys.readouterr()
    assert (exit_code, out) == (1, "")
    assert err.startswith(message.format(root=tmp_path))
    assert err.count("\n") == 1


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["publish"],
        ["check-pr"],
        _check_pr_args()[:-2],
        [*_check_pr_args(), "--extra"],
        ["assemble"],
        ["publish-plan", "--repo-root", "/repo", "--ref", "sha1"],
        ["notes", "--repo-root", "/repo", "--version", "0.8.0"],
        ["notes", "--repo-root", "/repo", "--version", "v0.8.0", "--repo-url", URL],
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

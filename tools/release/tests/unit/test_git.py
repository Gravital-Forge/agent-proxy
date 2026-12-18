import subprocess
from pathlib import Path

import pytest

from release_tools.errors import ReleaseError
from release_tools.git import repository


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """An empty git repository."""
    subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        ["git", "init", "--quiet", str(tmp_path)],  # noqa: S607 - the git CLI on PATH
        check=True,
    )
    return tmp_path


def test_git_runs_in_the_repository_and_returns_stdout(repo: Path) -> None:
    """The runner runs git in the root it was given and returns its stdout."""
    git = repository(repo)

    assert git("rev-parse", "--show-toplevel").strip() == str(repo.resolve())


def test_a_failing_git_is_one_line_naming_the_command(repo: Path) -> None:
    """A git that exits non-zero raises one line: the command, status, and stderr."""
    git = repository(repo)

    with pytest.raises(ReleaseError) as failed:
        git("cat-file", "blob", "HEAD:missing")

    message = str(failed.value)
    assert message.startswith("git cat-file blob HEAD:missing exited 128: fatal: ")
    assert "\n" not in message


def test_output_that_is_not_utf8_is_refused(repo: Path) -> None:
    """Output that does not decode as UTF-8 raises, naming the command."""
    blob = repo / "blob"
    blob.write_bytes(b"\xff\xfe")
    git = repository(repo)
    oid = git("hash-object", "-w", "blob").strip()

    with pytest.raises(ReleaseError) as failed:
        git("cat-file", "blob", oid)

    assert str(failed.value) == f"git cat-file blob {oid}: the output is not UTF-8"

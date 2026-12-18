import subprocess
from pathlib import Path
from typing import Protocol

from release_tools.errors import ReleaseError


class Git(Protocol):
    def __call__(self, *args: str) -> str:
        """Run git with args in one repository and return its stdout."""
        ...


def repository(root: Path) -> Git:
    """Return a Git that runs `git -C root`, failing with a ReleaseError."""

    def git(*args: str) -> str:
        command = " ".join(("git", *args))
        completed = subprocess.run(  # noqa: S603 - each argument is one argv item after git's
            ["git", "-C", str(root), *args],  # noqa: S607 - the git CLI on PATH
            capture_output=True,
            check=False,
        )
        if completed.returncode != 0:
            detail = " ".join(completed.stderr.decode(errors="replace").split())
            raise ReleaseError(
                f"{command} exited {completed.returncode}: {detail or 'no message'}"
            )
        try:
            return completed.stdout.decode()
        except UnicodeDecodeError:
            raise ReleaseError(f"{command}: the output is not UTF-8") from None

    return git

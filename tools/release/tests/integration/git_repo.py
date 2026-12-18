import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

PACKAGE_DIR = Path(__file__).parents[2]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
# The C locale with coercion and UTF-8 mode off makes ASCII Python's default
# file encoding; stdout stays UTF-8, so only the file reads and writes differ.
ASCII_LOCALE = {
    "LC_ALL": "C",
    "PYTHONCOERCECLOCALE": "0",
    "PYTHONUTF8": "0",
    "PYTHONIOENCODING": "utf-8",
}


class Repo:
    """A temporary git repository a test builds commit by commit."""

    def __init__(self, root: Path) -> None:
        """Create an empty repository at root, on main, with one commit."""
        self.root = root
        self.git("init", "--quiet", "--initial-branch=main")
        self.commit({"README.md": "# test\n", "core/app.py": "x = 1\n"})

    def git(self, *args: str) -> str:
        """Run git in the repository and return its stdout."""
        completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
            ["git", "-C", str(self.root), *args],  # noqa: S607 - the git CLI on PATH
            capture_output=True,
            check=True,
            env={**os.environ, **GIT_ENV},
            text=True,
        )
        return completed.stdout

    def commit(self, files: dict[str, str | None]) -> str:
        """Write each file, or delete it for None, commit, and return the SHA."""
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message", "change")
        return self.head()

    def branch(self, name: str) -> None:
        """Create the branch name at HEAD and switch to it."""
        self.git("switch", "--quiet", "--create", name)

    def switch(self, name: str) -> None:
        """Switch to the existing branch name."""
        self.git("switch", "--quiet", name)

    def merge(self, ref: str) -> str:
        """Merge ref into the current branch with a merge commit, and return its SHA."""
        self.git("merge", "--quiet", "--no-ff", "--no-edit", ref)
        return self.head()

    def tag(self, name: str, ref: str = "HEAD") -> None:
        """Create the lightweight tag name at ref."""
        self.git("tag", name, ref)

    def head(self) -> str:
        """Return the SHA of HEAD."""
        return self.git("rev-parse", "HEAD").strip()

    def read(self, name: str) -> str:
        """Return the working tree's file name."""
        return (self.root / name).read_text(encoding="utf-8")

    def changes(self) -> list[str]:
        """Return the sorted names the working tree's changes/ holds."""
        directory = self.root / "changes"
        return (
            sorted(path.name for path in directory.iterdir())
            if directory.exists()
            else []
        )


def release_tools(
    *args: str, env: Mapping[str, str] | None = None
) -> tuple[int, str, str]:
    """Run python -m release_tools with args, adding env to the environment.

    Returns:
        The exit, the stdout, and the stderr.
    """
    completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [sys.executable, "-m", "release_tools", *args],
        capture_output=True,
        check=False,
        cwd=PACKAGE_DIR,
        encoding="utf-8",
        env={**os.environ, **(env or {})},
    )
    return (completed.returncode, completed.stdout, completed.stderr)

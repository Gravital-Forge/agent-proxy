import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from release_tools.errors import ReleaseError
from release_tools.git import Git

CHANGES_DIR = "changes"
FRAGMENT_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*\.(patch|minor)\.md$")
REGULAR_FILE_MODES = frozenset({"100644", "100755"})

type Level = Literal["patch", "minor"]


@dataclass(frozen=True)
class Fragment:
    """One change fragment: its file name inside changes/, level, and body."""

    name: str
    level: Level
    body: str

    @property
    def path(self) -> str:
        """The fragment's path from the repository root."""
        return f"{CHANGES_DIR}/{self.name}"


@dataclass(frozen=True)
class FragmentScan:
    """The fragments a ref holds, and one error for each bad entry of changes/."""

    fragments: tuple[Fragment, ...]
    errors: tuple[str, ...]


def fragment_level(name: str) -> Level:
    """Return the level that name, a file name inside changes/, gives.

    Raises:
        ReleaseError: the name does not match FRAGMENT_NAME.
    """
    match = FRAGMENT_NAME.match(name)
    if match is None:
        raise ReleaseError(
            f"{CHANGES_DIR}/{name}: the name does not match {FRAGMENT_NAME.pattern}"
        )
    return "minor" if match[1] == "minor" else "patch"


def parse_fragment(name: str, text: str) -> Fragment:
    """Parse the fragment file named name, inside changes/, whose content is text.

    Raises:
        ReleaseError: the name does not match FRAGMENT_NAME, or the body is
            empty once stripped.
    """
    level = fragment_level(name)
    body = text.strip()
    if not body:
        raise ReleaseError(f"{CHANGES_DIR}/{name}: the body is empty")
    return Fragment(name=name, level=level, body=body)


def is_fragment_path(path: str) -> bool:
    """Whether path, from the repository root, names a fragment file."""
    directory, _, name = path.rpartition("/")
    return directory == CHANGES_DIR and FRAGMENT_NAME.match(name) is not None


def read_fragments(git: Git, ref: str) -> FragmentScan:
    """Read and parse every entry of changes/ at ref, through git."""
    listing = git("ls-tree", "-z", ref, f"{CHANGES_DIR}/")
    entries: list[tuple[str, str]] = []
    for entry in filter(None, listing.split("\0")):
        header, _, path = entry.partition("\t")
        entries.append((header.split(" ")[0], path))
    return read_entries(git, ref, entries)


def read_entries(
    git: Git, ref: str, entries: Iterable[tuple[str, str]]
) -> FragmentScan:
    """Read and parse each (mode, path) entry of changes/ at ref, through git.

    The mode alone tells a regular file: a directory, a symbolic link, and a
    submodule each have a mode of their own.
    """
    fragments: list[Fragment] = []
    errors: list[str] = []
    for mode, path in entries:
        if mode not in REGULAR_FILE_MODES:
            errors.append(f"{path}: not a regular file")
            continue
        name = path.removeprefix(f"{CHANGES_DIR}/")
        try:
            fragment_level(name)
            text = git("cat-file", "blob", f"{ref}:{path}")
            fragments.append(parse_fragment(name, text))
        except ReleaseError as error:
            errors.append(str(error))
    return FragmentScan(fragments=tuple(fragments), errors=tuple(errors))

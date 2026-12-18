from collections.abc import Sequence
from dataclasses import dataclass, replace

from release_tools.changelog import CHANGELOG, relative_link_targets
from release_tools.errors import ReleaseError
from release_tools.fragments import (
    CHANGES_DIR,
    Fragment,
    FragmentScan,
    is_fragment_path,
    read_fragments,
)
from release_tools.git import Git

RELEASE_BRANCH_PREFIX = "release/"
NO_RELEASE_LABEL = "no-release"
SHIPPED_PREFIXES = ("core/", "plugins/")

RELEASE_BRANCH_REASON = "a release/ branch, where only the fragment rules apply"
FRAGMENT_ADDED_REASON = "a fragment is added"
NO_RELEASE_LABEL_REASON = "the no-release label is set"
NOTHING_SHIPPED_REASON = "no shipped path changed"


@dataclass(frozen=True)
class Change:
    """One path the pull request changes, with its git name-status letter."""

    status: str
    path: str


@dataclass(frozen=True)
class Passed:
    reason: str


@dataclass(frozen=True)
class Failed:
    errors: tuple[str, ...]


def check_pr(
    git: Git, base: str, head: str, branch: str, labels: frozenset[str]
) -> Passed | Failed:
    """Judge the pull request from base to head on branch, carrying labels."""
    changes = read_changes(git, base, head)
    scan = read_fragments(git, head)
    link_errors = broken_links(git, head, scan.fragments)
    return judge(
        changes, replace(scan, errors=scan.errors + link_errors), branch, labels
    )


def broken_links(git: Git, head: str, fragments: Sequence[Fragment]) -> tuple[str, ...]:
    """Name each relative link target of fragments that head holds no path for.

    A target's #anchor is not part of its path. The Markdown lint checks these
    links only once a release writes them into CHANGELOG.md, so without this
    check a broken target fails the release pull request, not its own.
    """
    return tuple(
        f"{CHANGES_DIR}/{fragment.name}: the link {target} names no file or "
        f"directory at {head}"
        for fragment in fragments
        for target in relative_link_targets(fragment.body)
        if not _holds(git, head, target.partition("#")[0])
    )


def _holds(git: Git, head: str, path: str) -> bool:
    try:
        git("cat-file", "-e", f"{head}:{path}")
    except ReleaseError:
        return False
    return True


def read_changes(git: Git, base: str, head: str) -> tuple[Change, ...]:
    """Read the paths changed from base's merge base with head to head."""
    fields = git("diff", "--no-renames", "--name-status", "-z", f"{base}...{head}")
    tokens = fields.split("\0")[:-1]
    return tuple(
        Change(status=status, path=path)
        for status, path in zip(tokens[::2], tokens[1::2], strict=True)
    )


def judge(
    changes: Sequence[Change], scan: FragmentScan, branch: str, labels: frozenset[str]
) -> Passed | Failed:
    """Apply the fragment, changelog, and shipped-path rules to one pull request."""
    errors = list(scan.errors)
    if branch.startswith(RELEASE_BRANCH_PREFIX):
        return Failed(tuple(errors)) if errors else Passed(RELEASE_BRANCH_REASON)

    fragment_added = any(
        change.status == "A" and is_fragment_path(change.path) for change in changes
    )
    labelled = NO_RELEASE_LABEL in labels
    shipped = [
        change.path for change in changes if change.path.startswith(SHIPPED_PREFIXES)
    ]
    if any(change.path == CHANGELOG for change in changes):
        errors.append(f"{CHANGELOG} changes only on a {RELEASE_BRANCH_PREFIX} branch")
    if shipped and not fragment_added and not labelled:
        errors.append(
            f"{shipped[0]} is a shipped path, so the pull request adds a fragment "
            f"to {CHANGES_DIR}/ or carries the {NO_RELEASE_LABEL} label"
        )

    if errors:
        return Failed(tuple(errors))
    if fragment_added:
        return Passed(FRAGMENT_ADDED_REASON)
    if labelled:
        return Passed(NO_RELEASE_LABEL_REASON)
    return Passed(NOTHING_SHIPPED_REASON)

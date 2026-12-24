from collections.abc import Sequence
from dataclasses import dataclass, replace

from release_tools.errors import ReleaseError
from release_tools.fragments import (
    CHANGES_DIR,
    Fragment,
    FragmentScan,
    is_fragment_path,
    read_fragments,
)
from release_tools.git import Git
from release_tools.links import relative_link_targets

NO_RELEASE_LABEL = "no-release"
SHIPPED_PREFIXES = ("core/", "plugins/")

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


def check_pr(git: Git, base: str, head: str, labels: frozenset[str]) -> Passed | Failed:
    """Judge the pull request from base to head, carrying labels.

    Only the fragments the pull request adds or modifies have their links
    checked. A released fragment stays in changes/, so a later move of the file
    it links to must not fail every pull request after it.
    """
    changes = read_changes(git, base, head)
    scan = read_fragments(git, head)
    changed = {change.path for change in changes}
    link_errors = broken_links(
        git, head, [fragment for fragment in scan.fragments if fragment.path in changed]
    )
    return judge(changes, replace(scan, errors=scan.errors + link_errors), labels)


def broken_links(git: Git, head: str, fragments: Sequence[Fragment]) -> tuple[str, ...]:
    """Name each relative link target of fragments that head holds no path for.

    A target's #anchor is not part of its path. The release notes point each
    target at the tag's tree, so a broken target would publish a dead link.
    """
    return tuple(
        f"{fragment.path}: the link {target} names no file or directory at {head}"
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
    changes: Sequence[Change], scan: FragmentScan, labels: frozenset[str]
) -> Passed | Failed:
    """Apply the fragment and shipped-path rules to one pull request."""
    errors = list(scan.errors)
    fragment_added = any(
        change.status == "A" and is_fragment_path(change.path) for change in changes
    )
    labelled = NO_RELEASE_LABEL in labels
    shipped = [
        change.path for change in changes if change.path.startswith(SHIPPED_PREFIXES)
    ]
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

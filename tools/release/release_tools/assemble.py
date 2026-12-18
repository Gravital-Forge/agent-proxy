from collections.abc import Sequence
from pathlib import Path

from release_tools.changelog import CHANGELOG, first_version, insert_entry
from release_tools.errors import ReleaseError
from release_tools.fragments import CHANGES_DIR, Fragment, read_fragments
from release_tools.git import Git
from release_tools.version import Version, newest_tag, next_version


def assemble(git: Git, root: Path, ref: str) -> Version | None:
    """Write ref's next release into the working tree at root.

    Every input is read from ref through git. The next version counts up from
    the higher of the newest vX.Y.Z tag and ref's newest changelog version, so
    a release merged but not yet tagged is never assembled again or below.
    The working tree takes ref's CHANGELOG.md with the new entry, and loses
    each used fragment it holds.

    Returns:
        The assembled version, or None when ref holds no fragment.

    Raises:
        ReleaseError: an entry of changes/ is bad, HEAD has not merged ref, no
            vX.Y.Z tag exists, ref's changelog names no version, the higher of
            the two is 1.0.0 or above, a fragment has no merge order, or the
            changelog holds the version.
    """
    scan = read_fragments(git, ref)
    if scan.errors:
        raise ReleaseError("\n".join(scan.errors))
    _require_merged(git, ref)
    if not scan.fragments:
        return None
    changelog = git("cat-file", "blob", f"{ref}:{CHANGELOG}")
    version = next_version(
        max(newest_tag(git), first_version(changelog)),
        [fragment.level for fragment in scan.fragments],
    )
    ordered = in_merge_order(git, ref, scan.fragments)
    assembled = insert_entry(
        changelog, version, [fragment.body for fragment in ordered]
    )
    (root / CHANGELOG).write_text(assembled, encoding="utf-8")
    for fragment in ordered:
        (root / CHANGES_DIR / fragment.name).unlink(missing_ok=True)
    return version


def _require_merged(git: Git, ref: str) -> None:
    """Refuse a ref that is not an ancestor of HEAD.

    The working tree loses only the fragments it holds, so a fragment of ref
    that HEAD never merged would stay on ref and go into the next release too.
    read_fragments has already resolved ref, so a failure here means git's
    "not an ancestor" exit.
    """
    try:
        git("merge-base", "--is-ancestor", ref, "HEAD")
    except ReleaseError:
        raise ReleaseError(
            f"{ref} is not an ancestor of HEAD: merge {ref} first"
        ) from None


def in_merge_order(git: Git, ref: str, fragments: Sequence[Fragment]) -> list[Fragment]:
    """Sort fragments by the first-parent commit on ref that last added each.

    Fragments one commit adds sort by name.

    Raises:
        ReleaseError: no first-parent commit on ref adds a fragment.
    """
    log = git(
        "log",
        "--first-parent",
        "--reverse",
        "--no-renames",
        "--diff-filter=A",
        "--format=%H",
        "--name-only",
        ref,
        "--",
        f"{CHANGES_DIR}/",
    )
    added_by: dict[str, int] = {}
    commit = 0
    for line in filter(None, log.splitlines()):
        if line.startswith(f"{CHANGES_DIR}/"):
            added_by[line.removeprefix(f"{CHANGES_DIR}/")] = commit
        else:
            commit += 1
    for fragment in fragments:
        if fragment.name not in added_by:
            raise ReleaseError(
                f"{CHANGES_DIR}/{fragment.name}: no commit on {ref}'s "
                "first-parent history adds it"
            )
    return sorted(
        fragments, key=lambda fragment: (added_by[fragment.name], fragment.name)
    )

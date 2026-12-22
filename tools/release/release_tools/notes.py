from collections.abc import Sequence

from release_tools.errors import ReleaseError
from release_tools.fragments import CHANGES_DIR, Fragment, read_entries
from release_tools.git import Git
from release_tools.links import rewrite_links
from release_tools.version import Version, next_version, parse_tag, previous_release


def release_notes(git: Git, tag: str, main: str, repo_url: str) -> str:
    """Check tag against the release rule, and return its release notes.

    The notes are the bodies of the fragments pending at the tag's commit, in
    the order they merged, each relative link pointed at the tag's tree.

    Raises:
        ReleaseError: tag is not vX.Y.Z or names no tag, its commit is not an
            ancestor of main, no other vX.Y.Z tag is reachable from it, the
            previous release is 1.0.0 or above, no fragment is pending, a
            pending entry is bad, or the pending fragments call for another
            version.
    """
    version = parse_tag(tag)
    commit = _tag_commit(git, tag)
    _require_on_main(git, tag, commit, main)
    previous = previous_release(git, commit, tag)
    fragments = pending_fragments(git, previous, commit)
    if not fragments:
        raise ReleaseError(
            f"no fragment is pending since the previous release {previous.tag}"
        )
    expected = next_version(previous, [fragment.level for fragment in fragments])
    if version != expected:
        raise ReleaseError(f"the pending fragments call for {expected.tag}, not {tag}")
    ordered = in_merge_order(git, f"refs/tags/{previous.tag}..{commit}", fragments)
    return rewrite_links(
        "\n".join(fragment.body for fragment in ordered), version, repo_url
    )


def _tag_commit(git: Git, tag: str) -> str:
    """Return the commit tag names, read as refs/tags/<tag> so no branch answers."""
    try:
        resolved = git(
            "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"
        )
    except ReleaseError:
        raise ReleaseError(f"git holds no tag {tag}") from None
    return resolved.strip()


def _require_on_main(git: Git, tag: str, commit: str, main: str) -> None:
    """Refuse a commit that is not an ancestor of main.

    main is resolved first, so a failure of the ancestor check means git's
    "not an ancestor" exit and not a ref git cannot read.
    """
    main_commit = git("rev-parse", "--verify", f"{main}^{{commit}}").strip()
    try:
        git("merge-base", "--is-ancestor", commit, main_commit)
    except ReleaseError:
        raise ReleaseError(
            f"the tag {tag} is at {commit}, which is not an ancestor of {main}"
        ) from None


def pending_fragments(git: Git, previous: Version, commit: str) -> list[Fragment]:
    """Read the fragments commit adds to changes/ since the previous release.

    A fragment the previous release's tree holds is never read.

    Raises:
        ReleaseError: a pending entry is not a regular file, breaks the name
            rule, or has an empty body. Every bad entry is named on one line.
    """
    raw = git(
        "diff",
        "--no-renames",
        "--diff-filter=A",
        "--raw",
        "-z",
        f"refs/tags/{previous.tag}",
        commit,
        "--",
        f"{CHANGES_DIR}/",
    )
    tokens = raw.split("\0")[:-1]
    entries = [
        (header.split(" ")[1], path)
        for header, path in zip(tokens[::2], tokens[1::2], strict=True)
    ]
    scan = read_entries(git, commit, entries)
    if scan.errors:
        raise ReleaseError("; ".join(scan.errors))
    return list(scan.fragments)


def in_merge_order(
    git: Git, revisions: str, fragments: Sequence[Fragment]
) -> list[Fragment]:
    """Sort fragments by the first-parent commit of revisions that last added each.

    Fragments one commit adds sort by name.

    Raises:
        ReleaseError: no first-parent commit of revisions adds a fragment.
    """
    log = git(
        "log",
        "--first-parent",
        "--reverse",
        "--no-renames",
        "--diff-filter=A",
        "--format=%H",
        "--name-only",
        revisions,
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
                f"{fragment.path}: no first-parent commit of {revisions} adds it"
            )
    return sorted(
        fragments, key=lambda fragment: (added_by[fragment.name], fragment.name)
    )

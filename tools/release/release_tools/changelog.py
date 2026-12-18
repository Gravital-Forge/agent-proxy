import re
from collections.abc import Sequence

from release_tools.errors import ReleaseError
from release_tools.version import VERSION, Version, parse_version

CHANGELOG = "CHANGELOG.md"
HEADING_PREFIX = "## "
CODE_SPAN = r"(?<!`)(?P<ticks>`+)(?!`)(?s:.+?)(?<!`)(?P=ticks)(?!`)"
INLINE_LINK_TARGET = r"(?<=\]\()(?:<(?P<angled>[^<>\n]+)>|(?P<bare>[^)\s<][^)\s]*))"
CODE_SPAN_OR_LINK_TARGET = re.compile(f"(?P<code>{CODE_SPAN})|{INLINE_LINK_TARGET}")
ABSOLUTE_PREFIXES = ("http://", "https://", "mailto:", "#", "/")


def _heading(version: Version) -> str:
    return f"{HEADING_PREFIX}{version}"


def insert_entry(text: str, version: Version, bodies: Sequence[str]) -> str:
    """Return text with version's entry before its first level 2 heading.

    The entry is the heading, a blank line, the bodies joined by one newline,
    and a blank line. With no level 2 heading, the entry ends the text.

    Raises:
        ReleaseError: text already holds the version's heading.
    """
    lines = text.splitlines(keepends=True)
    heading = _heading(version)
    if any(line.rstrip("\n") == heading for line in lines):
        raise ReleaseError(f"{CHANGELOG} already holds {heading}")
    entry = f"{heading}\n\n" + "\n".join(bodies) + "\n"
    for index, line in enumerate(lines):
        if line.startswith(HEADING_PREFIX):
            return "".join(lines[:index]) + entry + "\n" + "".join(lines[index:])
    return text.rstrip("\n") + "\n\n" + entry


def first_version(text: str) -> Version:
    """Return the version the first ## X.Y.Z heading of text names.

    Raises:
        ReleaseError: no heading names a version.
    """
    for line in text.splitlines():
        name = line.removeprefix(HEADING_PREFIX)
        if line.startswith(HEADING_PREFIX) and VERSION.match(name):
            return parse_version(name)
    raise ReleaseError(f"{CHANGELOG} holds no {HEADING_PREFIX}X.Y.Z heading")


def entry_body(text: str, version: Version) -> str:
    """Return the stripped lines between version's heading and the next one.

    Raises:
        ReleaseError: text holds no entry for version.
    """
    lines = text.splitlines()
    heading = _heading(version)
    if heading not in lines:
        raise ReleaseError(f"{CHANGELOG} holds no {heading} entry")
    start = lines.index(heading) + 1
    end = next(
        (
            index
            for index in range(start, len(lines))
            if lines[index].startswith(HEADING_PREFIX)
        ),
        len(lines),
    )
    return "\n".join(lines[start:end]).strip()


def _relative_target(match: re.Match[str]) -> str | None:
    """Return the relative link target match holds, or None for anything else."""
    target = match["angled"] or match["bare"]
    if target is None or target.startswith(ABSOLUTE_PREFIXES):
        return None
    return target


def relative_link_targets(markdown: str) -> list[str]:
    """Return each relative inline link target of markdown, without its brackets.

    These are the targets rewrite_links points at the tag: a code span holds
    none.
    """
    return [
        target
        for match in CODE_SPAN_OR_LINK_TARGET.finditer(markdown)
        if (target := _relative_target(match)) is not None
    ]


def rewrite_links(markdown: str, version: Version, repo_url: str) -> str:
    """Point every relative inline link target of markdown at the vX.Y.Z tree.

    A code span is kept as written, and an angle-bracket target keeps its
    brackets.
    """

    def rewrite(match: re.Match[str]) -> str:
        target = _relative_target(match)
        if target is None:
            return match[0]
        rewritten = f"{repo_url}/blob/{version.tag}/{target}"
        return rewritten if match["bare"] else f"<{rewritten}>"

    return CODE_SPAN_OR_LINK_TARGET.sub(rewrite, markdown)

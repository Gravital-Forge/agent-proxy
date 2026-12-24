import re

from release_tools.version import Version

CODE_SPAN = r"(?<!`)(?P<ticks>`+)(?!`)(?s:.+?)(?<!`)(?P=ticks)(?!`)"
INLINE_LINK_TARGET = r"(?<=\]\()(?:<(?P<angled>[^<>\n]+)>|(?P<bare>[^)\s<][^)\s]*))"
CODE_SPAN_OR_LINK_TARGET = re.compile(f"(?P<code>{CODE_SPAN})|{INLINE_LINK_TARGET}")
ABSOLUTE_PREFIXES = ("http://", "https://", "mailto:", "#", "/")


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

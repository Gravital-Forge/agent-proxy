import pytest

from release_tools.changelog import (
    entry_body,
    first_version,
    insert_entry,
    relative_link_targets,
    rewrite_links,
)
from release_tools.errors import ReleaseError
from release_tools.version import Version

CHANGELOG = """\
# Changelog

This file holds one entry per release, newest first.

## 0.8.0

- Eight.
  - Nested.

## 0.7.0

- Seven.
"""

URL = "https://github.com/Gravital-Forge/agent-proxy"
BLOB = f"{URL}/blob/v0.8.0"


def test_the_entry_goes_immediately_before_the_first_level_2_heading() -> None:
    """The heading, a blank line, the bodies, and a blank line precede ## 0.8.0."""
    assembled = insert_entry(CHANGELOG, Version(0, 9, 0), ["- Nine.", "- Also."])

    assert assembled == CHANGELOG.replace(
        "## 0.8.0\n", "## 0.9.0\n\n- Nine.\n- Also.\n\n## 0.8.0\n"
    )


def test_a_level_3_heading_is_not_the_insert_point() -> None:
    """Only a line that starts with "## " marks the insert point."""
    text = "# Changelog\n\n### Notes\n\n## 0.1.0\n\n- One.\n"

    assert insert_entry(text, Version(0, 2, 0), ["- Two."]) == (
        "# Changelog\n\n### Notes\n\n## 0.2.0\n\n- Two.\n\n## 0.1.0\n\n- One.\n"
    )


def test_the_insert_point_is_any_level_2_heading_not_only_a_version() -> None:
    """A "## " heading that names no version still marks the insert point."""
    text = "# Changelog\n\n## Older releases\n\nSee git.\n"

    assert insert_entry(text, Version(0, 1, 0), ["- One."]) == (
        "# Changelog\n\n## 0.1.0\n\n- One.\n\n## Older releases\n\nSee git.\n"
    )


def test_a_changelog_with_no_level_2_heading_takes_the_entry_at_its_end() -> None:
    """With nothing to insert before, the entry follows the text after a blank line."""
    assert insert_entry("# Changelog\n", Version(0, 1, 0), ["- One."]) == (
        "# Changelog\n\n## 0.1.0\n\n- One.\n"
    )


def test_a_changelog_that_holds_the_version_already_is_refused() -> None:
    """Assembling 0.8.0 into a changelog with ## 0.8.0 is an error."""
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md already holds ## 0\.8\.0$"):
        insert_entry(CHANGELOG, Version(0, 8, 0), ["- Again."])


def test_the_first_version_heading_names_the_version() -> None:
    """The first ## X.Y.Z heading wins, past any other level 2 heading."""
    text = "# Changelog\n\n## Unreleased\n\n## 0.10.0\n\n- Ten.\n\n## 0.9.0\n"

    assert first_version(text) == Version(0, 10, 0)


@pytest.mark.parametrize(
    "text", ["# Changelog\n", "## Unreleased\n", "## v0.8.0\n", "### 0.8.0\n"]
)
def test_a_changelog_with_no_version_heading_is_an_error(text: str) -> None:
    """A changelog whose headings name no X.Y.Z has no first version."""
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md holds no ## X\.Y\.Z"):
        first_version(text)


def test_the_entry_body_runs_to_the_next_level_2_heading() -> None:
    """The body is the lines between the heading and the next ## heading, stripped."""
    assert entry_body(CHANGELOG, Version(0, 8, 0)) == "- Eight.\n  - Nested."


def test_the_last_entry_body_runs_to_the_end() -> None:
    """The oldest entry's body ends where the file ends."""
    assert entry_body(CHANGELOG, Version(0, 7, 0)) == "- Seven."


def test_the_entry_heading_matches_the_whole_line() -> None:
    """## 0.8.01 is not the heading of 0.8.0."""
    text = "## 0.8.01\n\n- Wrong.\n\n## 0.8.0\n\n- Right.\n"

    assert entry_body(text, Version(0, 8, 0)) == "- Right."


def test_a_version_with_no_entry_is_an_error() -> None:
    """Notes for a version the changelog does not hold are refused."""
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md holds no ## 0\.6\.0 entry"):
        entry_body(CHANGELOG, Version(0, 6, 0))


@pytest.mark.parametrize(
    ("markdown", "rewritten"),
    [
        (
            "- The [brightdata](plugins/brightdata/README.md) plugin.",
            f"- The [brightdata]({BLOB}/plugins/brightdata/README.md) plugin.",
        ),
        (
            "As [The actions](plugins/brightdata/README.md#the-actions) gives.",
            f"As [The actions]({BLOB}/plugins/brightdata/README.md#the-actions) gives.",
        ),
        (
            '[a](docs/a.md "A title") and [b](docs/b.md)',
            f'[a]({BLOB}/docs/a.md "A title") and [b]({BLOB}/docs/b.md)',
        ),
        ("![logo](docs/logo.png)", f"![logo]({BLOB}/docs/logo.png)"),
    ],
)
def test_a_relative_link_target_points_at_the_tag(
    markdown: str, rewritten: str
) -> None:
    """A relative target becomes <url>/blob/vX.Y.Z/<target>, its anchor kept."""
    assert rewrite_links(markdown, Version(0, 8, 0), URL) == rewritten


@pytest.mark.parametrize(
    "target",
    [
        "http://example.com/a.md",
        "https://example.com/a.md",
        "mailto:ops@example.com",
        "#the-actions",
        "/plugins/brightdata/README.md",
    ],
)
def test_a_target_with_an_excluded_prefix_is_kept(target: str) -> None:
    """Absolute, mail, anchor-only, and root-relative targets stay as written."""
    markdown = f"- See [here]({target})."

    assert rewrite_links(markdown, Version(0, 8, 0), URL) == markdown


def test_text_that_is_no_inline_link_is_kept() -> None:
    """Brackets and parentheses that form no inline link are left alone."""
    markdown = "- A [note] (docs/a.md) and `f(x)` and [ref][1]."

    assert rewrite_links(markdown, Version(0, 8, 0), URL) == markdown


@pytest.mark.parametrize(
    ("markdown", "rewritten"),
    [
        ("- Write `[a](docs/a.md)`.", "- Write `[a](docs/a.md)`."),
        ("- Write ``x`](docs/a.md)``.", "- Write ``x`](docs/a.md)``."),
        (
            "- Write `[a](docs/a.md)`, as [b](docs/b.md) does.",
            f"- Write `[a](docs/a.md)`, as [b]({BLOB}/docs/b.md) does.",
        ),
        (
            "- An unclosed `` ` and [b](docs/b.md).",
            f"- An unclosed `` ` and [b]({BLOB}/docs/b.md).",
        ),
    ],
)
def test_a_link_inside_a_code_span_is_kept(markdown: str, rewritten: str) -> None:
    """A code span is literal text, so a link form inside it is no link."""
    assert rewrite_links(markdown, Version(0, 8, 0), URL) == rewritten


@pytest.mark.parametrize(
    ("markdown", "rewritten"),
    [
        ("[a](<docs/a b.md>)", f"[a](<{BLOB}/docs/a b.md>)"),
        ("[a](<docs/a.md#part>)", f"[a](<{BLOB}/docs/a.md#part>)"),
        ("[a](<https://example.com/a b>)", "[a](<https://example.com/a b>)"),
    ],
)
def test_an_angle_bracket_target_is_rewritten_inside_its_brackets(
    markdown: str, rewritten: str
) -> None:
    """The whole target between < and > moves to the tag, brackets kept."""
    assert rewrite_links(markdown, Version(0, 8, 0), URL) == rewritten


def test_relative_link_targets_are_the_targets_rewrite_links_moves() -> None:
    """Absolute targets and code spans give none; an angle target loses <>."""
    markdown = (
        "- [a](docs/a.md#part) and `[b](docs/b.md)` and [c](https://x.example/c)\n"
        '  and [d](<docs/d e.md>) and [f](#here) and ![g](docs/g.png "G").\n'
    )

    assert relative_link_targets(markdown) == [
        "docs/a.md#part",
        "docs/d e.md",
        "docs/g.png",
    ]

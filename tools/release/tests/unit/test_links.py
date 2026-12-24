import pytest

from release_tools.links import relative_link_targets, rewrite_links
from release_tools.version import Version

URL = "https://github.com/Gravital-Forge/agent-proxy"
BLOB = f"{URL}/blob/v0.8.0"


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

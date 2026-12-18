from git_repo import ASCII_LOCALE, Repo, release_tools

URL = "https://github.com/Gravital-Forge/agent-proxy"


def test_a_non_ascii_entry_prints_under_an_ascii_locale(repo: Repo) -> None:
    """The changelog is read as UTF-8, whatever the locale's encoding."""
    repo.commit({"CHANGELOG.md": "# Changelog\n\n## 0.8.0\n\n- Café → Straße.\n"})

    assert release_tools(
        "notes",
        "--repo-root",
        str(repo.root),
        "--version",
        "0.8.0",
        "--repo-url",
        URL,
        env=ASCII_LOCALE,
    ) == (0, "- Café → Straße.\n", "")

from datetime import timedelta
from pathlib import Path

import pytest
from neon_plugin import settings
from neon_plugin.errors import RefusalError

ROOT = "/home/agent/neon-env"
GRANT_ENV = {
    "NEON_PROJECT_ID": "example-project-123456",
    "NEON_PARENT_BRANCH_ID": "br-example-parent-123456",
    "NEON_BRANCH_PREFIX": "e2e-run",
    "NEON_BRANCH_TTL_MINUTES": "120",
    "NEON_ROLE_NAME": "app_owner",
    "NEON_DATABASE_NAME": "app-db",
    "AGENT_PROXY_ROOTS": f'["{ROOT}"]',
}
ONE_ROOT = "the grant must give exactly one root"


def _environ(**changes: str | None) -> dict[str, str]:
    """Return GRANT_ENV with each change applied, a None value removing its key."""
    environ = dict(GRANT_ENV)
    for name, value in changes.items():
        if value is None:
            del environ[name]
        else:
            environ[name] = value
    return environ


def _refusal(environ: dict[str, str]) -> str:
    """Return the reason load refuses environ with."""
    with pytest.raises(RefusalError) as refused:
        settings.load(environ)
    return str(refused.value)


def test_load_returns_every_setting() -> None:
    """A complete grant env loads into one Settings value."""
    assert settings.load(GRANT_ENV) == settings.Settings(
        project_id="example-project-123456",
        parent_branch_id="br-example-parent-123456",
        branch_prefix="e2e-run",
        branch_ttl=timedelta(minutes=120),
        role_name="app_owner",
        database_name="app-db",
        root=Path(ROOT),
    )


def test_settings_are_frozen() -> None:
    """A loaded Settings value cannot change."""
    loaded = settings.load(GRANT_ENV)

    with pytest.raises(AttributeError):
        loaded.branch_prefix = "other"


@pytest.mark.parametrize(
    "name",
    [
        "NEON_PROJECT_ID",
        "NEON_PARENT_BRANCH_ID",
        "NEON_BRANCH_PREFIX",
        "NEON_BRANCH_TTL_MINUTES",
        "NEON_ROLE_NAME",
        "NEON_DATABASE_NAME",
    ],
)
@pytest.mark.parametrize("value", [None, ""])
def test_load_refuses_an_unset_or_empty_setting(name: str, value: str | None) -> None:
    """An unset or empty grant setting is refused by name."""
    assert _refusal(_environ(**{name: value})) == f"{name} is not set"


@pytest.mark.parametrize("value", ["example-project-123456", "a", "0abc", "x-1-y"])
def test_load_accepts_a_project_id(value: str) -> None:
    """A project id of lower-case letters, digits, and '-' loads."""
    assert settings.load(_environ(NEON_PROJECT_ID=value)).project_id == value


@pytest.mark.parametrize(
    "value", ["-abc", "Abc", "a_b", "a/b", "a b", "abc\n", "a.b", "abé"]
)
def test_load_refuses_a_malformed_project_id(value: str) -> None:
    """A project id outside the pattern is refused, quoting the value."""
    assert _refusal(_environ(NEON_PROJECT_ID=value)) == (
        f"NEON_PROJECT_ID must match '[a-z0-9][a-z0-9-]*', got {value!r}"
    )


@pytest.mark.parametrize("value", ["br-a", "br-example-parent-123456", "br-0-"])
def test_load_accepts_a_parent_branch_id(value: str) -> None:
    """A parent branch id of 'br-' then lower-case letters, digits, and '-' loads."""
    assert settings.load(_environ(NEON_PARENT_BRANCH_ID=value)).parent_branch_id == (
        value
    )


@pytest.mark.parametrize(
    "value", ["br-", "br_abc", "BR-abc", "br-Abc", "abc", "br-a/b", "br-a\n"]
)
def test_load_refuses_a_malformed_parent_branch_id(value: str) -> None:
    """A parent branch id outside the pattern is refused, quoting the value."""
    assert _refusal(_environ(NEON_PARENT_BRANCH_ID=value)) == (
        f"NEON_PARENT_BRANCH_ID must match 'br-[a-z0-9-]+', got {value!r}"
    )


@pytest.mark.parametrize("value", ["run", "e2e-run", "a1-b2-c3", "r" * 40])
def test_load_accepts_a_branch_prefix(value: str) -> None:
    """Lower-case words joined by single '-', up to 40 characters, load."""
    assert settings.load(_environ(NEON_BRANCH_PREFIX=value)).branch_prefix == value


@pytest.mark.parametrize(
    "value",
    ["run-", "-run", "e2e--run", "1run", "Run", "run_x", "run x", "run\n", "ré"],
)
def test_load_refuses_a_malformed_branch_prefix(value: str) -> None:
    """A prefix outside the pattern is refused, quoting the value."""
    assert _refusal(_environ(NEON_BRANCH_PREFIX=value)) == (
        f"NEON_BRANCH_PREFIX must match '[a-z][a-z0-9]*(-[a-z0-9]+)*', got {value!r}"
    )


def test_load_refuses_a_branch_prefix_over_40_characters() -> None:
    """A prefix of 41 characters is refused, quoting the value."""
    value = "r" * 41

    assert _refusal(_environ(NEON_BRANCH_PREFIX=value)) == (
        f"NEON_BRANCH_PREFIX must be at most 40 characters, got {value!r}"
    )


@pytest.mark.parametrize(
    ("value", "minutes"), [("1", 1), ("120", 120), ("43199", 43199)]
)
def test_load_reads_the_ttl_as_minutes(value: str, minutes: int) -> None:
    """The TTL is a whole number of minutes, from 1 to 43199."""
    assert settings.load(_environ(NEON_BRANCH_TTL_MINUTES=value)).branch_ttl == (
        timedelta(minutes=minutes)
    )


@pytest.mark.parametrize(
    "value",
    [
        "0",
        "43200",
        "100000",
        "0120",
        "+120",
        "-1",
        "1.5",
        "120 ",
        "120\n",
        "١٢",
        "1" * 5000,
    ],
)
def test_load_refuses_a_malformed_ttl(value: str) -> None:
    """A TTL that is not a plain whole number from 1 to 43199 is refused."""
    assert _refusal(_environ(NEON_BRANCH_TTL_MINUTES=value)) == (
        "NEON_BRANCH_TTL_MINUTES must be a whole number of minutes from 1 to "
        f"43199, got {value!r}"
    )


@pytest.mark.parametrize("name", ["NEON_ROLE_NAME", "NEON_DATABASE_NAME"])
@pytest.mark.parametrize("value", ["a", "_x", "App_Owner-1", "a" * 63])
def test_load_accepts_a_role_or_database_name(name: str, value: str) -> None:
    """A role or database name of up to 63 word characters and '-' loads."""
    loaded = settings.load(_environ(**{name: value}))

    assert value in (loaded.role_name, loaded.database_name)


@pytest.mark.parametrize("name", ["NEON_ROLE_NAME", "NEON_DATABASE_NAME"])
@pytest.mark.parametrize("value", ["1abc", "-abc", "a b", "a.b", "a" * 64, "a\n"])
def test_load_refuses_a_malformed_role_or_database_name(name: str, value: str) -> None:
    """A role or database name outside the pattern is refused, quoting the value."""
    assert _refusal(_environ(**{name: value})) == (
        f"{name} must match '[A-Za-z_][A-Za-z0-9_-]{{0,62}}', got {value!r}"
    )


def test_load_refuses_when_the_roots_are_unset() -> None:
    """A grant env without AGENT_PROXY_ROOTS is refused."""
    assert _refusal(_environ(AGENT_PROXY_ROOTS=None)) == (
        f"{ONE_ROOT}: AGENT_PROXY_ROOTS is not set"
    )


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        f'["{ROOT}", "/home/agent/other"]',
        "",
        "not json",
        f'"{ROOT}"',
        "[1]",
        '["relative/path"]',
        f'{{"root": "{ROOT}"}}',
        "[" * 100000,
    ],
)
def test_load_refuses_roots_other_than_one_absolute_path(value: str) -> None:
    """AGENT_PROXY_ROOTS other than an array of one absolute path is refused."""
    assert _refusal(_environ(AGENT_PROXY_ROOTS=value)) == (
        f"{ONE_ROOT}: AGENT_PROXY_ROOTS must be a JSON array of one absolute path, "
        f"got {value!r}"
    )

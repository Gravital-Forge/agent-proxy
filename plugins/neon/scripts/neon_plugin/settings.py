"""The grant's settings: its env, and the one root the core names."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from neon_plugin.errors import RefusalError

ROOTS_ENV_NAME = "AGENT_PROXY_ROOTS"
PROJECT_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
PARENT_BRANCH_ID_PATTERN = re.compile(r"br-[a-z0-9-]+")
BRANCH_PREFIX_PATTERN = re.compile(r"[a-z][a-z0-9]*(-[a-z0-9]+)*")
BRANCH_PREFIX_MAX_CHARACTERS = 40
POSTGRES_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,62}")
# Five digits at most, so int() never meets a string past its digit limit.
TTL_MINUTES_PATTERN = re.compile(r"[1-9][0-9]{0,4}")
MAX_TTL_MINUTES = 43199
ONE_ROOT = "the grant must give exactly one root"


@dataclass(frozen=True)
class Settings:
    project_id: str
    parent_branch_id: str
    branch_prefix: str
    branch_ttl: timedelta
    role_name: str
    database_name: str
    root: Path


def load(environ: Mapping[str, str]) -> Settings:
    """Return the grant's settings that environ holds.

    Raises:
        RefusalError: a setting is unset, empty, or malformed, or
            AGENT_PROXY_ROOTS names other than exactly one absolute path.
    """
    return Settings(
        project_id=_matching(environ, "NEON_PROJECT_ID", PROJECT_ID_PATTERN),
        parent_branch_id=_matching(
            environ, "NEON_PARENT_BRANCH_ID", PARENT_BRANCH_ID_PATTERN
        ),
        branch_prefix=_branch_prefix(environ),
        branch_ttl=_branch_ttl(environ),
        role_name=_matching(environ, "NEON_ROLE_NAME", POSTGRES_NAME_PATTERN),
        database_name=_matching(environ, "NEON_DATABASE_NAME", POSTGRES_NAME_PATTERN),
        root=_root(environ),
    )


def _matching(environ: Mapping[str, str], name: str, pattern: re.Pattern[str]) -> str:
    """Return the setting name, which must match pattern in full.

    Raises:
        RefusalError: the setting is unset or empty, or does not match.
    """
    value = _required(environ, name)
    if not pattern.fullmatch(value):
        raise RefusalError(f"{name} must match '{pattern.pattern}', got {value!r}")
    return value


def _branch_prefix(environ: Mapping[str, str]) -> str:
    """Return NEON_BRANCH_PREFIX.

    Raises:
        RefusalError: the prefix is unset, empty, malformed, or too long.
    """
    name = "NEON_BRANCH_PREFIX"
    value = _matching(environ, name, BRANCH_PREFIX_PATTERN)
    if len(value) > BRANCH_PREFIX_MAX_CHARACTERS:
        raise RefusalError(
            f"{name} must be at most {BRANCH_PREFIX_MAX_CHARACTERS} characters, "
            f"got {value!r}"
        )
    return value


def _branch_ttl(environ: Mapping[str, str]) -> timedelta:
    """Return NEON_BRANCH_TTL_MINUTES as a duration.

    Raises:
        RefusalError: the TTL is unset or empty, or is not a whole number of
            minutes, in plain decimal, from 1 to MAX_TTL_MINUTES.
    """
    name = "NEON_BRANCH_TTL_MINUTES"
    value = _required(environ, name)
    if not TTL_MINUTES_PATTERN.fullmatch(value) or int(value) > MAX_TTL_MINUTES:
        raise RefusalError(
            f"{name} must be a whole number of minutes from 1 to {MAX_TTL_MINUTES}, "
            f"got {value!r}"
        )
    return timedelta(minutes=int(value))


def _root(environ: Mapping[str, str]) -> Path:
    """Return the one root path AGENT_PROXY_ROOTS names.

    Raises:
        RefusalError: the variable is unset, or is not a JSON array of
            exactly one absolute path.
    """
    value = environ.get(ROOTS_ENV_NAME)
    if value is None:
        raise RefusalError(f"{ONE_ROOT}: {ROOTS_ENV_NAME} is not set")
    malformed = RefusalError(
        f"{ONE_ROOT}: {ROOTS_ENV_NAME} must be a JSON array of one absolute path, "
        f"got {value!r}"
    )
    try:
        roots = json.loads(value)
    # Deep nesting exhausts the decoder's recursion limit.
    except (ValueError, RecursionError) as error:
        raise malformed from error
    match roots:
        case [str(root)] if root.startswith("/"):
            return Path(root)
        case _:
            raise malformed


def _required(environ: Mapping[str, str], name: str) -> str:
    """Return the setting name.

    Raises:
        RefusalError: the setting is unset or empty.
    """
    value = environ.get(name, "")
    if not value:
        raise RefusalError(f"{name} is not set")
    return value

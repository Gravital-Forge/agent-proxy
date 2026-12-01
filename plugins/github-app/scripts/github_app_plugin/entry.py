"""The provider's executable: it prints one installation token, or one failure line."""

import json
import os
import re
import sys
import time
from collections.abc import Mapping

from github_app_plugin import api, app_jwt
from github_app_plugin.errors import ProviderError

FAILURE_PREFIX = "github-app plugin failed: "
FAILURE_EXIT = 1
APP_ID_NAME = "GITHUB_APP_ID"
INSTALLATION_ID_NAME = "GITHUB_INSTALLATION_ID"
REPOSITORIES_NAME = "GITHUB_TOKEN_REPOSITORIES"
PERMISSIONS_NAME = "GITHUB_TOKEN_PERMISSIONS"
DIGITS = re.compile(r"[0-9]+")
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
PERMISSION_NAME = re.compile(r"[a-z_]+")
PERMISSION_LEVELS = frozenset({"read", "write", "admin"})
MAX_REPOSITORIES = 500


def main() -> int:
    """Print the installation's token and expiry as one JSON line, and return 0.

    Any failure prints one line on stderr, which never holds the key, the
    JWT, or a token, and returns 1.
    """
    try:
        token = installation_token(os.environ, int(time.time()))
    except ProviderError as error:
        print(f"{FAILURE_PREFIX}{error}", file=sys.stderr)
        return FAILURE_EXIT
    output = {"value": token.value, "expires_at": token.expires_at}
    print(json.dumps(output, separators=(",", ":")))
    return 0


def installation_token(environ: Mapping[str, str], now: int) -> api.InstallationToken:
    """Return the token GitHub issues to the App's installation at Unix time now.

    Raises:
        ProviderError: an ID is unset or not digits, the key cannot sign, or
            GitHub gives no token.
    """
    app_id = _id(environ, APP_ID_NAME)
    installation_id = _id(environ, INSTALLATION_ID_NAME)
    narrowing = _narrowing(environ)
    jwt = app_jwt.build_jwt(app_id, now, app_jwt.KEY_PATH)
    return api.request_token(installation_id, jwt, narrowing)


def _narrowing(environ: Mapping[str, str]) -> api.Narrowing:
    """Return the narrowing the two optional variables set.

    Raises:
        ProviderError: a variable is set but empty or holds a bad item.
    """
    repositories = _items(environ, REPOSITORIES_NAME)
    permissions = _items(environ, PERMISSIONS_NAME)
    return api.Narrowing(
        repositories=(None if repositories is None else _repositories(repositories)),
        permissions=None if permissions is None else _permissions(permissions),
    )


def _items(environ: Mapping[str, str], name: str) -> list[str] | None:
    """Return the stripped items of the comma-separated variable, or None if unset.

    Raises:
        ProviderError: the variable is set but empty, or holds an empty item.
    """
    value = environ.get(name)
    if value is None:
        return None
    if not value.strip():
        raise ProviderError(f"{name} is set but empty; unset it for no narrowing")
    items = [item.strip() for item in value.split(",")]
    if "" in items:
        raise ProviderError(f"{name} holds an empty item: {value!r}")
    return items


def _repositories(items: list[str]) -> tuple[str, ...]:
    """Return items as repository names.

    Raises:
        ProviderError: a name is invalid or repeats, or there are too many.
    """
    for item in items:
        if not REPOSITORY_NAME.fullmatch(item) or item in {".", ".."}:
            raise ProviderError(
                f"{REPOSITORIES_NAME} item {item!r} is not a repository name: "
                "use 1 to 100 of A-Z a-z 0-9 . _ - and not . or .."
            )
    repeated = [item for item in items if items.count(item) > 1]
    if repeated:
        raise ProviderError(f"{REPOSITORIES_NAME} repeats {repeated[0]!r}")
    if len(items) > MAX_REPOSITORIES:
        raise ProviderError(
            f"{REPOSITORIES_NAME} holds {len(items)} names; "
            f"GitHub allows at most {MAX_REPOSITORIES}"
        )
    return tuple(items)


def _permissions(items: list[str]) -> tuple[tuple[str, str], ...]:
    """Return items as name and level pairs.

    Raises:
        ProviderError: an item is not a name:level pair, a name or level is
            invalid, or a name repeats.
    """
    levels: dict[str, str] = {}
    for item in items:
        if item.count(":") != 1:
            raise ProviderError(f"{PERMISSIONS_NAME} item {item!r} is not name:level")
        permission, level = item.split(":")
        if not PERMISSION_NAME.fullmatch(permission):
            raise ProviderError(
                f"{PERMISSIONS_NAME} item {item!r} has a permission name "
                "outside [a-z_]+"
            )
        if level not in PERMISSION_LEVELS:
            raise ProviderError(
                f"{PERMISSIONS_NAME} item {item!r} has a level other than "
                "read, write, or admin"
            )
        if permission in levels:
            raise ProviderError(
                f"{PERMISSIONS_NAME} repeats the permission {permission!r}"
            )
        levels[permission] = level
    return tuple(levels.items())


def _id(environ: Mapping[str, str], name: str) -> str:
    """Return the ID the variable name holds.

    Raises:
        ProviderError: the variable is unset or empty, or holds anything but
            ASCII digits.
    """
    value = environ.get(name, "")
    if not value:
        raise ProviderError(f"{name} is not set; the provided credential's env sets it")
    if not DIGITS.fullmatch(value):
        raise ProviderError(f"{name} is not a string of digits: {value!r}")
    return value

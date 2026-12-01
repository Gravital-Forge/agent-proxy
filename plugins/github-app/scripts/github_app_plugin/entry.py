"""The provider's executable: it prints one installation token, or one failure line."""

import functools
import json
import os
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from github_app_plugin import api, app_jwt, azure
from github_app_plugin.errors import ProviderError

FAILURE_PREFIX = "github-app plugin failed: "
FAILURE_EXIT = 1
APP_ID_NAME = "GITHUB_APP_ID"
INSTALLATION_ID_NAME = "GITHUB_INSTALLATION_ID"
REPOSITORIES_NAME = "GITHUB_TOKEN_REPOSITORIES"
PERMISSIONS_NAME = "GITHUB_TOKEN_PERMISSIONS"
KEY_ID_NAME = "AZURE_KEY_VAULT_KEY_ID"
CLIENT_ID_NAME = "AZURE_CLIENT_ID"
KEY_ID_SHAPE = "https://<vault>.vault.azure.net/keys/<name>/<version>"
KEY_ID = re.compile(
    r"https://[a-z0-9-]{3,24}\.vault\.azure\.net"
    r"/keys/[A-Za-z0-9-]{1,127}/[0-9A-Fa-f]{32}"
)
GUID = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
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

    The App key file signs the JWT, unless AZURE_KEY_VAULT_KEY_ID names a
    Key Vault key to sign it.

    Raises:
        ProviderError: an ID is unset or not digits, a narrowing or Azure
            setting is bad, the key cannot sign, or GitHub gives no token.
    """
    app_id = _id(environ, APP_ID_NAME)
    installation_id = _id(environ, INSTALLATION_ID_NAME)
    narrowing = _narrowing(environ)
    key_id = environ.get(KEY_ID_NAME)
    if key_id is None:
        jwt = app_jwt.build_jwt(app_id, now, app_jwt.KEY_PATH)
    else:
        jwt = app_jwt.sign_jwt(app_id, now, _key_vault_signer(environ, key_id))
    return api.request_token(installation_id, jwt, narrowing)


def _key_vault_signer(environ: Mapping[str, str], key_id: str) -> app_jwt.Signer:
    """Return the signer by the Key Vault key key_id, with no request sent yet.

    Raises:
        ProviderError: the key ID or the client ID is malformed or unset, or
            the App key file is present too.
    """
    if not KEY_ID.fullmatch(key_id):
        raise ProviderError(
            f"{KEY_ID_NAME} is not a versioned key identifier {KEY_ID_SHAPE}: "
            f"{key_id!r}"
        )
    client_id = environ.get(CLIENT_ID_NAME, "")
    if not client_id:
        raise ProviderError(
            f"{CLIENT_ID_NAME} is not set; "
            "Key Vault signing needs the managed identity's client ID"
        )
    if not GUID.fullmatch(client_id):
        raise ProviderError(f"{CLIENT_ID_NAME} is not a GUID: {client_id!r}")
    if Path(app_jwt.KEY_PATH).exists():
        raise ProviderError(
            f"the App key at {app_jwt.KEY_PATH} and {KEY_ID_NAME} "
            "are both set; give one signer"
        )
    return functools.partial(azure.sign, key_id, client_id)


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
    if len(items) > MAX_REPOSITORIES:
        raise ProviderError(
            f"{REPOSITORIES_NAME} holds {len(items)} names; "
            f"GitHub allows at most {MAX_REPOSITORIES}"
        )
    seen: set[str] = set()
    for item in items:
        if not REPOSITORY_NAME.fullmatch(item) or item in {".", ".."}:
            raise ProviderError(
                f"{REPOSITORIES_NAME} item {item!r} is not a repository name: "
                "use 1 to 100 of A-Z a-z 0-9 . _ - and not . or .."
            )
        if item in seen:
            raise ProviderError(f"{REPOSITORIES_NAME} repeats {item!r}")
        seen.add(item)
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

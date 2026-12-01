"""The one POST that asks GitHub for an installation token."""

import http.client
import json
import urllib.request
from dataclasses import dataclass

from github_app_plugin import transport
from github_app_plugin.errors import ProviderError

API_URL = "https://api.github.com"
USER_AGENT = "agent-proxy-github-app-plugin"
API_VERSION = "2022-11-28"
ISSUED_STATUS = 201


@dataclass(frozen=True)
class InstallationToken:
    """An installation token and its expiry, as GitHub's answer gives them."""

    value: str
    expires_at: str


@dataclass(frozen=True)
class Narrowing:
    """The members that narrow an installation token; None leaves one out."""

    repositories: tuple[str, ...] | None = None
    permissions: tuple[tuple[str, str], ...] | None = None


def request_token(
    installation_id: str, jwt: str, narrowing: Narrowing | None = None
) -> InstallationToken:
    """Return the token GitHub issues for the installation, asked with the App's JWT.

    The request follows no redirect, so the JWT goes to the API host and
    nowhere else. The body is empty unless narrowing sets a member; None
    narrows nothing.

    Raises:
        ProviderError: the answer is not a 201 holding a token and its
            expiry, or the request failed. The reason never quotes the JWT
            or a token.
    """
    path = f"/app/installations/{installation_id}/access_tokens"
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    narrowing_body = _narrowing_body(narrowing)
    if narrowing_body:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(  # noqa: S310 - the URL is built from the API_URL constant
        f"{API_URL}{path}", data=narrowing_body, method="POST", headers=headers
    )
    try:
        status, body = transport.answer(request)
    except (OSError, http.client.HTTPException) as error:
        raise ProviderError(f"POST {path} failed: {error}") from error
    if status != ISSUED_STATUS:
        message = transport.json_object(body).get("message")
        raise ProviderError(
            f"POST {path} answered {status}{transport.reason(message, 'message')}"
        )
    return _issued_token(path, body)


def _narrowing_body(narrowing: Narrowing | None) -> bytes:
    """Return the JSON body for narrowing, or an empty body when it sets nothing."""
    if narrowing is None:
        return b""
    members: dict[str, object] = {}
    if narrowing.repositories is not None:
        members["repositories"] = list(narrowing.repositories)
    if narrowing.permissions is not None:
        members["permissions"] = dict(narrowing.permissions)
    if not members:
        return b""
    return json.dumps(members, separators=(",", ":")).encode()


def _issued_token(path: str, body: bytes) -> InstallationToken:
    """Return the token and expiry a 201's body holds.

    Raises:
        ProviderError: the body holds no non-empty token string, or no
            expires_at string. The reason never quotes the body.
    """
    answer = transport.json_object(body)
    token = answer.get("token")
    expires_at = answer.get("expires_at")
    if not isinstance(token, str) or not token or not isinstance(expires_at, str):
        raise ProviderError(
            f"POST {path} answered {ISSUED_STATUS} "
            "without a token and an expires_at string"
        )
    return InstallationToken(value=token, expires_at=expires_at)

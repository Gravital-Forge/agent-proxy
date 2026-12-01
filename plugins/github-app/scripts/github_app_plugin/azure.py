"""The Key Vault signer: an access token from IMDS, then Key Vault's sign operation.

IMDS is plain HTTP, so its request goes through the cage's http_proxy; Key
Vault is HTTPS, so its request goes through HTTPS_PROXY.
"""

import base64
import binascii
import hashlib
import http.client
import json
import re
import urllib.parse
import urllib.request

from github_app_plugin import app_jwt, transport
from github_app_plugin.errors import ProviderError

IMDS_URL = "http://169.254.169.254/metadata/identity/oauth2/token"
IMDS_API_VERSION = "2018-02-01"
VAULT_RESOURCE = "https://vault.azure.net"
SIGN_API_VERSION = "7.4"
ANSWERED_STATUS = 200
BASE64URL = re.compile(r"[A-Za-z0-9_-]+={0,2}")


def sign(key_id: str, client_id: str, signing_input: bytes) -> bytes:
    """Return the RS256 signature of signing_input by the Key Vault key key_id.

    The managed identity client_id authenticates to Key Vault. Neither
    request follows a redirect, so the access token goes to the vault and
    nowhere else.

    Raises:
        ProviderError: IMDS gives no access token, Key Vault gives no
            signature, or a request gets no answer. The reason never quotes
            the access token.
    """
    access_token = _access_token(client_id)
    digest = hashlib.sha256(signing_input).digest()
    return _signature(key_id, access_token, digest)


def _access_token(client_id: str) -> str:
    """Return IMDS's access token to Key Vault for the managed identity client_id.

    Raises:
        ProviderError: the answer is not a 200 holding an access_token string,
            or the request got no answer.
    """
    query = urllib.parse.urlencode(
        {
            "api-version": IMDS_API_VERSION,
            "resource": VAULT_RESOURCE,
            "client_id": client_id,
        }
    )
    request = urllib.request.Request(  # noqa: S310 - the URL is built from the IMDS_URL constant
        f"{IMDS_URL}?{query}", headers={"Metadata": "true"}
    )
    label = f"GET {IMDS_URL}"
    status, answer = _answer(label, request)
    if status != ANSWERED_STATUS:
        description = transport.reason(
            answer.get("error_description"), "error_description"
        )
        raise ProviderError(f"{label} answered {status}{description}")
    access_token = answer.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise ProviderError(
            f"{label} answered {ANSWERED_STATUS} without an access_token string"
        )
    return access_token


def _signature(key_id: str, access_token: str, digest: bytes) -> bytes:
    """Return Key Vault's RS256 signature of the SHA-256 digest by the key key_id.

    Raises:
        ProviderError: the answer is not a 200 holding a base64url value
            string, or the request got no answer.
    """
    path = f"{key_id}/sign"
    body = {"alg": "RS256", "value": app_jwt.base64url(digest)}
    request = urllib.request.Request(  # noqa: S310 - the key ID was checked to be an https vault URL
        f"{path}?api-version={SIGN_API_VERSION}",
        data=json.dumps(body, separators=(",", ":")).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
    )
    label = f"POST {path}"
    status, answer = _answer(label, request)
    if status != ANSWERED_STATUS:
        error = answer.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        raise ProviderError(
            f"{label} answered {status}{transport.reason(message, 'error message')}"
        )
    signature = _decoded(answer.get("value"))
    if signature is None:
        raise ProviderError(
            f"{label} answered {ANSWERED_STATUS} without a base64url value string"
        )
    return signature


def _answer(
    label: str, request: urllib.request.Request
) -> tuple[int, dict[str, object]]:
    """Send request, and return its answer's status and its body as a JSON object.

    Raises:
        ProviderError: the request got no answer; the reason starts with label.
    """
    try:
        status, body = transport.answer(request)
    except (OSError, http.client.HTTPException) as error:
        raise ProviderError(f"{label} failed: {error}") from error
    return status, transport.json_object(body)


def _decoded(value: object) -> bytes | None:
    """Return the bytes of a base64url string, or None when value is not one."""
    if not isinstance(value, str) or not BASE64URL.fullmatch(value):
        return None
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except binascii.Error:
        return None

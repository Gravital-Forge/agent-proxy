"""What every request shares: one answer, no redirect, and a short reason.

The opener keeps urllib's proxy handler, which reads HTTP_PROXY, http_proxy,
and HTTPS_PROXY, and its default TLS context, which reads SSL_CERT_FILE.
"""

import json
import urllib.error
import urllib.request
from email.message import Message
from typing import IO

TIMEOUT_SECONDS = 20
# An RS256 JWT's signature alone is longer than this, so a message that echoes
# the request's Authorization header can never quote a whole JWT.
REASON_CHARACTERS = 200


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect handler that follows nothing, so a 3xx raises HTTPError."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        """Decline every redirect."""


def answer(request: urllib.request.Request) -> tuple[int, bytes]:
    """Send request, and return its answer's status and body, a 3xx to 5xx included.

    Raises:
        OSError: the request got no answer.
        http.client.HTTPException: the answer was not HTTP.
    """
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        response = opener.open(request, timeout=TIMEOUT_SECONDS)
    except urllib.error.HTTPError as refusal:
        with refusal:
            return refusal.code, refusal.read()
    with response:
        return response.status, response.read()


def reason(message: object, name: str) -> str:
    """Return a failure reason's tail: message on one line and cut, or its absence.

    name names the member that holds message, for when it is not a string.
    """
    if not isinstance(message, str):
        return f" with no {name}"
    return f": {' '.join(message.split())[:REASON_CHARACTERS]}"


def json_object(body: bytes) -> dict[str, object]:
    """Return body decoded as a JSON object, or an empty one when it is not one."""
    try:
        decoded = json.loads(body)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}

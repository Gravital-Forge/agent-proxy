"""The HTTP layer: requests to the Neon API.

Every opener keeps urllib's proxy handler, which reads HTTPS_PROXY, and its
default TLS context, which reads SSL_CERT_FILE.
"""

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from email.message import Message
from typing import IO

from neon_plugin.errors import ApiError, RefusalError

BASE_URL = "https://console.neon.tech/api/v2"
CREDENTIAL_ENV_NAME = "NEON_API_KEY"
USER_AGENT = "agent-proxy-neon-plugin"
TIMEOUT_SECONDS = 30
REASON_BODY_CHARACTERS = 200
RETRIED_STATUSES = frozenset({423, 429, 503})
FIRST_RETRY_SECONDS = 0.5
LONGEST_RETRY_SECONDS = 8
SAFE_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")

clock = time.monotonic
sleep = time.sleep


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


def request(
    method: str,
    path: str,
    *,
    deadline: float,
    query: Mapping[str, str] | None = None,
    body: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Return the JSON object Neon answers method on path with.

    The request carries the key and follows no redirect, so the key goes to
    the API host and nowhere else. A 423, 429, or 503 answer is sent again
    after a growing sleep, while the sleep ends before deadline, a
    time.monotonic() value.

    Raises:
        RefusalError: NEON_API_KEY is unset or empty, or holds a character
            that is not visible ASCII.
        ApiError: the answer is not a 2xx holding a JSON object, the request
            failed, or deadline passed before the request could start.
    """
    label = f"{method} {path}"
    prepared = _prepare(method, path, query, body)
    answer = _send_with_retry(prepared, label, deadline)
    return _json_object(label, answer)


def safe_path_segment(value: object) -> str:
    """Return value when it is safe to place in a URL path as one segment.

    The reason quotes nothing of value: it comes from a 2xx answer, which can
    hold a password.

    Raises:
        ApiError: value is not a string of letters, digits, '_', and '-'.
    """
    if isinstance(value, str) and SAFE_PATH_SEGMENT.fullmatch(value):
        return value
    raise ApiError("a Neon answer holds an id that is not safe in a URL path")


def _prepare(
    method: str,
    path: str,
    query: Mapping[str, str] | None,
    body: Mapping[str, object] | None,
) -> urllib.request.Request:
    """Return the request for method on path, carrying the key.

    Raises:
        RefusalError: NEON_API_KEY is unset, empty, or not visible ASCII.
    """
    url = f"{BASE_URL}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    return urllib.request.Request(  # noqa: S310 - the URL is built from the BASE_URL constant
        url, data=data, headers=headers, method=method
    )


def _token() -> str:
    """Return NEON_API_KEY without the whitespace around it.

    A CR or an LF in a header makes http.client raise an error that quotes
    the whole header, key included.

    Raises:
        RefusalError: NEON_API_KEY is unset or empty, or holds a character
            that is not visible ASCII. The reason never quotes the key.
    """
    token = os.environ.get(CREDENTIAL_ENV_NAME, "").strip()
    if not token:
        raise RefusalError(f"{CREDENTIAL_ENV_NAME} is not set")
    if not VISIBLE_ASCII.fullmatch(token):
        raise RefusalError(
            f"{CREDENTIAL_ENV_NAME} holds a character that is not visible ASCII"
        )
    return token


def _send_with_retry(
    prepared: urllib.request.Request, label: str, deadline: float
) -> bytes:
    """Send prepared until an answer is not 423, 429, or 503, and return its body.

    Raises:
        ApiError: the last answer is not a 2xx, the request failed, or
            deadline passed before it could start.
    """
    pause = FIRST_RETRY_SECONDS
    opener = urllib.request.build_opener(_NoRedirect())
    while True:
        try:
            return _send(opener, prepared, label, deadline)
        except ApiError as failure:
            if failure.status not in RETRIED_STATUSES or clock() + pause >= deadline:
                raise
        sleep(pause)
        pause = min(pause * 2, LONGEST_RETRY_SECONDS)


def _send(
    opener: urllib.request.OpenerDirector,
    prepared: urllib.request.Request,
    label: str,
    deadline: float,
) -> bytes:
    """Send prepared through opener once, and return the body of its 2xx answer.

    Raises:
        ApiError: the answer is not a 2xx, the request failed, or deadline
            has passed.
    """
    remaining = deadline - clock()
    if remaining <= 0:
        raise ApiError(f"{label} was not sent: its deadline has passed")
    try:
        return _answer_body(opener, prepared, label, min(TIMEOUT_SECONDS, remaining))
    except (OSError, http.client.HTTPException) as error:
        raise ApiError(f"{label} failed: {error}") from error


def _answer_body(
    opener: urllib.request.OpenerDirector,
    prepared: urllib.request.Request,
    label: str,
    timeout: float,
) -> bytes:
    """Send prepared through opener, and return the body of its 2xx answer.

    Raises:
        ApiError: the answer is not a 2xx.
    """
    try:
        response = opener.open(prepared, timeout=timeout)
    except urllib.error.HTTPError as answer:
        with answer:
            text = answer.read().decode("utf-8", errors="replace")
            raise ApiError(
                f"{label} answered {answer.code}: {text[:REASON_BODY_CHARACTERS]}",
                status=answer.code,
            ) from answer
    with response:
        return response.read()


def _json_object(label: str, body: bytes) -> dict[str, object]:
    """Return body decoded as a JSON object.

    The reason quotes nothing of body: a 2xx answer can hold a password.

    Raises:
        ApiError: body is not a JSON object.
    """
    try:
        decoded = json.loads(body)
    # Deep nesting exhausts the decoder's recursion limit.
    except (ValueError, RecursionError):
        decoded = None
    if not isinstance(decoded, dict):
        raise ApiError(f"{label} answered a body that is not a JSON object")
    return decoded

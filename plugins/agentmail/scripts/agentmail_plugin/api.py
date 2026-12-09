"""The HTTP layer: requests to the AgentMail API.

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

from agentmail_plugin.errors import ApiError, RefusalError

BASE_URL = "https://api.agentmail.to/v0"
CREDENTIAL_ENV_NAME = "AGENTMAIL_API_KEY"
USER_AGENT = "agent-proxy-agentmail-plugin"
TIMEOUT_SECONDS = 30
REASON_BODY_CHARACTERS = 200
RETRIED_STATUS = 429
FIRST_RETRY_SECONDS = 0.5
LONGEST_RETRY_SECONDS = 8
UNUSABLE_PATH_SEGMENTS = frozenset({"", ".", ".."})
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")

clock = time.monotonic
sleep = time.sleep

type QueryValue = str | int | list[str]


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
    query: Mapping[str, QueryValue] | None = None,
    body: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Return the JSON object AgentMail answers method on path with.

    The path is already percent-encoded, each ID through path_segment. The
    request carries the key and follows no redirect, so the key goes to the API
    host and nowhere else. A 429 answer is sent again after a growing sleep,
    while the sleep ends before deadline, a time.monotonic() value. No other
    status is sent again, so a send is never sent twice.

    Raises:
        RefusalError: AGENTMAIL_API_KEY is unset or empty, or holds a character
            that is not visible ASCII.
        ApiError: the answer is not a 2xx holding a JSON object, the request
            failed, or deadline passed before the request could start.
    """
    label = f"{method} {path}"
    prepared = _prepare(method, path, query, body)
    answer = _send_with_retry(prepared, label, deadline)
    return _json_object(label, answer)


def path_segment(value: str) -> str:
    """Return value percent-encoded to stay one URL path segment.

    An '@' stays, because an inbox ID is its address.

    Raises:
        RefusalError: value is empty, '.', or '..'.
    """
    if value in UNUSABLE_PATH_SEGMENTS:
        raise RefusalError(f"'{value}' cannot be a path segment")
    return urllib.parse.quote(value, safe="@")


def _prepare(
    method: str,
    path: str,
    query: Mapping[str, QueryValue] | None,
    body: Mapping[str, object] | None,
) -> urllib.request.Request:
    """Return the request for method on path, carrying the key.

    Raises:
        RefusalError: AGENTMAIL_API_KEY is unset, empty, or not visible ASCII.
    """
    url = f"{BASE_URL}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query, doseq=True)}"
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
    """Return AGENTMAIL_API_KEY without the whitespace around it.

    A CR or an LF in a header makes http.client raise an error that quotes
    the whole header, key included.

    Raises:
        RefusalError: AGENTMAIL_API_KEY is unset or empty, or holds a character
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
    """Send prepared until an answer is not a 429, and return its body.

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
            if failure.status != RETRIED_STATUS or clock() + pause >= deadline:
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

    The reason quotes nothing of body: a 2xx answer can hold mail.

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

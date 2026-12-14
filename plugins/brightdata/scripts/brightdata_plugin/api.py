"""The HTTP layer: requests to the Bright Data API.

Every opener keeps urllib's proxy handler, which reads HTTPS_PROXY, and its
default TLS context, which reads SSL_CERT_FILE.
"""

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from typing import IO

from brightdata_plugin.errors import ApiError, RefusalError

ENDPOINT = "https://ub.api.brightdata.com/request"
CREDENTIAL_ENV_NAME = "BRIGHTDATA_API_KEY"
USER_AGENT = "agent-proxy-brightdata-plugin"
LABEL = "POST /request"
MAX_BODY_BYTES = 10 * 1024 * 1024
REASON_CHARACTERS = 200
RETRIED_STATUS = 429
FIRST_RETRY_SECONDS = 0.5
LONGEST_RETRY_SECONDS = 8
LOWEST_TARGET_STATUS = 100
HIGHEST_TARGET_STATUS = 599
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")

clock = time.monotonic
sleep = time.sleep


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes
    cut: bool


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


def request(body: Mapping[str, object], *, deadline: float) -> Answer:
    """Return the answer Bright Data gives to body, posted to its request API.

    The request carries the key and follows no redirect, so the key goes to the
    API host and nowhere else. The answer's status is the target's, from the
    x-brd-status-code header, when that header holds one, and the HTTP status
    otherwise. A 429 failure is sent again after a growing sleep, while the
    sleep ends before deadline, a time.monotonic() value. No other status is
    sent again.

    Raises:
        RefusalError: BRIGHTDATA_API_KEY is unset or empty, or holds a
            character that is not visible ASCII.
        ApiError: the answer carries x-brd-error, or is a non-2xx that is not a
            target's answer, the request failed, or deadline passed before the
            request could start.
    """
    return _send_with_retry(_prepare(body), deadline)


def _prepare(body: Mapping[str, object]) -> urllib.request.Request:
    """Return the request that posts body, carrying the key.

    Raises:
        RefusalError: BRIGHTDATA_API_KEY is unset, empty, or not visible ASCII.
    """
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    return urllib.request.Request(
        ENDPOINT, data=json.dumps(body).encode(), headers=headers, method="POST"
    )


def _token() -> str:
    """Return BRIGHTDATA_API_KEY without the whitespace around it.

    A CR or an LF in a header makes http.client raise an error that quotes
    the whole header, key included.

    Raises:
        RefusalError: BRIGHTDATA_API_KEY is unset or empty, or holds a
            character that is not visible ASCII. The reason never quotes the
            key.
    """
    token = os.environ.get(CREDENTIAL_ENV_NAME, "").strip()
    if not token:
        raise RefusalError(f"{CREDENTIAL_ENV_NAME} is not set")
    if not VISIBLE_ASCII.fullmatch(token):
        raise RefusalError(
            f"{CREDENTIAL_ENV_NAME} holds a character that is not visible ASCII"
        )
    return token


def _send_with_retry(prepared: urllib.request.Request, deadline: float) -> Answer:
    """Send prepared until its failure is not a 429, and return its answer.

    Raises:
        ApiError: the last answer is a failure, the request failed, or
            deadline passed before it could start.
    """
    pause = FIRST_RETRY_SECONDS
    opener = urllib.request.build_opener(_NoRedirect())
    while True:
        try:
            return _send(opener, prepared, deadline)
        except ApiError as failure:
            if failure.status != RETRIED_STATUS or clock() + pause >= deadline:
                raise
        sleep(pause)
        pause = min(pause * 2, LONGEST_RETRY_SECONDS)


def _send(
    opener: urllib.request.OpenerDirector,
    prepared: urllib.request.Request,
    deadline: float,
) -> Answer:
    """Send prepared through opener once, and return its answer.

    The socket timeout is the time left before deadline: a rendered page can
    take longer than 30 seconds to send its first byte.

    Raises:
        ApiError: the answer is a failure, the request failed, or deadline has
            passed.
    """
    remaining = deadline - clock()
    if remaining <= 0:
        raise ApiError(f"{LABEL} was not sent: its deadline has passed")
    try:
        return _answer(opener, prepared, remaining)
    except (OSError, http.client.HTTPException) as error:
        raise ApiError(f"{LABEL} failed: {error}") from error


def _answer(
    opener: urllib.request.OpenerDirector,
    prepared: urllib.request.Request,
    timeout: float,
) -> Answer:
    """Send prepared through opener, and return the answer it gets.

    A non-2xx answer is read like a 2xx one, because it can be the target's
    own answer.

    Raises:
        ApiError: the answer is a failure.
    """
    try:
        response = opener.open(prepared, timeout=timeout)
    except urllib.error.HTTPError as answer:
        response = answer
    with response:
        # One byte more than the limit shows that the body ran past it.
        body = response.read(MAX_BODY_BYTES + 1)
        status = response.status
        headers = response.headers
    _require_whole(body, headers)
    target_status = _target_status(headers)
    _raise_failure(status, headers, body, target_status)
    return Answer(
        status=status if target_status is None else target_status,
        body=body[:MAX_BODY_BYTES],
        cut=len(body) > MAX_BODY_BYTES,
    )


def _require_whole(body: bytes, headers: Message) -> None:
    """Return when body holds the whole length the answer declares, or the limit.

    A read with a size returns a short body as it is when the answer declares
    its length, where a read with no size raises.

    Raises:
        http.client.IncompleteRead: the body ends short of the declared length.
    """
    declared = (headers.get("Content-Length") or "").strip()
    if not (declared.isascii() and declared.isdigit()):
        return
    owed = min(int(declared), MAX_BODY_BYTES + 1) - len(body)
    if owed > 0:
        raise http.client.IncompleteRead(body, owed)


def _target_status(headers: Message) -> int | None:
    """Return the target's status from x-brd-status-code, or None if it has none."""
    value = (headers.get("x-brd-status-code") or "").strip()
    if not (value.isascii() and value.isdigit()):
        return None
    status = int(value)
    if LOWEST_TARGET_STATUS <= status <= HIGHEST_TARGET_STATUS:
        return status
    return None


def _raise_failure(
    status: int, headers: Message, body: bytes, target_status: int | None
) -> None:
    """Return when the answer is a success or the target's own, else raise.

    Raises:
        ApiError: the answer carries x-brd-error, or is a non-2xx without a
            target status.
    """
    error = headers.get("x-brd-error")
    if error is not None:
        reason = f"{LABEL} answered {status} from Bright Data: "
        reason += error[:REASON_CHARACTERS]
        code = headers.get("x-brd-error-code") or headers.get("x-brd-err-code")
        if code:
            reason += f" ({code[:REASON_CHARACTERS]})"
        raise ApiError(reason, status=status)
    if not 200 <= status < 300 and target_status is None:
        text = body.decode("utf-8", errors="replace")
        raise ApiError(
            f"{LABEL} answered {status}: {text[:REASON_CHARACTERS]}", status=status
        )

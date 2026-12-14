import http
import http.client
import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest
from brightdata_plugin import api
from brightdata_plugin.errors import ApiError, RefusalError

URL = "https://ub.api.brightdata.com/request"
TOKEN = "unit-brightdata-key"
SECRET_TEXT = "unit-secret-9f8e7d"
BODY = {"zone": "unit_zone", "url": "https://example.com/", "format": "raw"}
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
START = 1000.0
FAR = START + 600
LIMIT = 10 * 1024 * 1024

type Reply = tuple[int, dict[str, str], bytes | io.RawIOBase] | bytes


class StalledBody(io.RawIOBase):
    """A body stream that times out on its first read."""

    def readable(self) -> bool:
        """Report that the stream is readable."""
        return True

    def readinto(self, buffer: memoryview) -> int:
        """Time out instead of filling buffer."""
        raise TimeoutError("timed out")


class WireSocket:
    """A socket that holds the bytes a server sent, and then closes."""

    def __init__(self, wire: bytes) -> None:
        """Hold wire as the bytes to read."""
        self.wire = wire

    def makefile(self, mode: str) -> io.BytesIO:
        """Return a file over the bytes."""
        return io.BytesIO(self.wire)


def _wire_response(wire: bytes) -> http.client.HTTPResponse:
    """Return the response http.client itself makes of wire, as urllib gets it."""
    response = http.client.HTTPResponse(WireSocket(wire))
    response.begin()
    # urllib's HTTP handler sets these two on every response.
    response.url = URL
    response.msg = response.reason
    return response


class FakeTransport(urllib.request.HTTPSHandler):
    """An HTTPS handler that answers from a queue and records each request."""

    def __init__(self) -> None:
        """Start with no replies, no requests, and no failure."""
        super().__init__()
        self.replies: list[Reply] = []
        self.seen: list[urllib.request.Request] = []
        self.timeouts: list[float] = []
        self.failure: urllib.error.URLError | None = None

    def reply(self, *replies: Reply) -> None:
        """Answer with replies in turn, repeating the last."""
        self.replies = list(replies)

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        """Record req, then raise the failure or send its next reply."""
        self.seen.append(req)
        # One request object can be sent again, so its timeout is read now.
        self.timeouts.append(req.timeout)
        if self.failure is not None:
            raise self.failure
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, bytes):
            return _wire_response(reply)
        status, headers, body = reply
        message = Message()
        for name, value in headers.items():
            message[name] = value
        stream = io.BytesIO(body) if isinstance(body, bytes) else body
        response = urllib.response.addinfourl(stream, message, req.full_url, status)
        # urllib's error processor reads the reason phrase from msg.
        response.msg = http.HTTPStatus(status).phrase
        return response


class FakeClock:
    """A monotonic clock that moves only when something sleeps."""

    def __init__(self) -> None:
        """Start at START with no sleeps."""
        self.now = START
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        """Return the current time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Record seconds, and move the time on by them."""
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Put a FakeClock in place of the HTTP layer's clock and sleep."""
    fake = FakeClock()
    monkeypatch.setattr(api, "clock", fake.monotonic)
    monkeypatch.setattr(api, "sleep", fake.sleep)
    return fake


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> FakeTransport:
    """Put a FakeTransport in every opener, clear the proxies, and set the key."""
    fake = FakeTransport()
    fake.reply((200, {}, b"{}"))
    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: build_opener(*handlers, fake),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BRIGHTDATA_API_KEY", TOKEN)
    return fake


def _failure(deadline: float = FAR) -> ApiError:
    """Return the ApiError a request of BODY fails with."""
    with pytest.raises(ApiError) as raised:
        api.request(BODY, deadline=deadline)
    return raised.value


def test_the_constants() -> None:
    """The endpoint, the credential's variable, and the limits are fixed values."""
    assert api.ENDPOINT == URL
    assert api.CREDENTIAL_ENV_NAME == "BRIGHTDATA_API_KEY"
    assert api.MAX_BODY_BYTES == LIMIT


def test_a_request_posts_the_json_body_with_exactly_these_headers(
    transport: FakeTransport,
) -> None:
    """The request is a POST of the body as JSON, with the key and three headers."""
    api.request(BODY, deadline=FAR)

    [request] = transport.seen
    assert request.get_method() == "POST"
    assert request.full_url == URL
    assert json.loads(request.data) == BODY
    assert request.headers == {
        "Authorization": f"Bearer {TOKEN}",
        "Content-type": "application/json",
        "User-agent": "agent-proxy-brightdata-plugin",
    }


@pytest.mark.parametrize("status", [200, 201])
def test_a_2xx_answer_is_returned_with_its_body_and_status(
    transport: FakeTransport, status: int
) -> None:
    """A 2xx answer with no x-brd headers returns its HTTP status and body."""
    transport.reply((status, {}, b"# Page"))

    assert api.request(BODY, deadline=FAR) == api.Answer(
        status=status, body=b"# Page", cut=False
    )


def test_an_empty_body_is_returned(transport: FakeTransport) -> None:
    """A 2xx answer with no body returns empty bytes."""
    transport.reply((200, {}, b""))

    assert api.request(BODY, deadline=FAR) == api.Answer(200, b"", cut=False)


@pytest.mark.parametrize(
    ("header", "status"),
    [("404", 404), ("200", 200), (" 301 ", 301), ("100", 100), ("599", 599)],
)
def test_the_target_status_header_gives_the_answers_status(
    transport: FakeTransport, header: str, status: int
) -> None:
    """The x-brd-status-code header, parsed, is the answer's status."""
    transport.reply((200, {"x-brd-status-code": header}, b"gone"))

    assert api.request(BODY, deadline=FAR) == api.Answer(status, b"gone", cut=False)


@pytest.mark.parametrize(
    "header", ["99", "600", "0", "-200", "abc", "", "20.0", "2_00", "²00", "200 OK"]
)
def test_a_target_status_header_that_does_not_parse_falls_back(
    transport: FakeTransport, header: str
) -> None:
    """A header outside 100 to 599, or not an integer, leaves the HTTP status."""
    transport.reply((200, {"x-brd-status-code": header}, b"ok"))

    assert api.request(BODY, deadline=FAR) == api.Answer(200, b"ok", cut=False)


@pytest.mark.parametrize("status", [403, 404, 502])
def test_a_non_2xx_with_a_target_status_is_the_targets_answer(
    transport: FakeTransport, status: int
) -> None:
    """A non-2xx with a parsing x-brd-status-code and no x-brd-error is returned."""
    transport.reply((status, {"x-brd-status-code": "404"}, b"# Not found"))

    assert api.request(BODY, deadline=FAR) == api.Answer(404, b"# Not found", False)
    assert len(transport.seen) == 1


def test_a_non_2xx_with_a_target_status_is_not_retried(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A target's own 429 is its answer: it is returned, not sent again."""
    transport.reply((429, {"x-brd-status-code": "429"}, b"slow down"))

    assert api.request(BODY, deadline=FAR) == api.Answer(429, b"slow down", False)
    assert clock.sleeps == []
    assert len(transport.seen) == 1


def test_a_body_of_exactly_the_limit_is_not_cut(transport: FakeTransport) -> None:
    """A body of MAX_BODY_BYTES is returned whole."""
    transport.reply((200, {}, b"x" * LIMIT))

    answer = api.request(BODY, deadline=FAR)

    assert len(answer.body) == LIMIT
    assert answer.cut is False


def test_a_body_one_byte_over_the_limit_is_cut(transport: FakeTransport) -> None:
    """A body of one byte more than MAX_BODY_BYTES keeps the first MAX_BODY_BYTES."""
    transport.reply((200, {}, b"x" * LIMIT + b"y"))

    answer = api.request(BODY, deadline=FAR)

    assert answer.body == b"x" * LIMIT
    assert answer.cut is True


def test_a_failure_body_over_the_limit_still_fails(transport: FakeTransport) -> None:
    """An error answer larger than the limit fails with its first characters."""
    transport.reply((500, {}, b"x" * (LIMIT + 5)))

    assert str(_failure()) == f"POST /request answered 500: {'x' * 200}"


@pytest.mark.parametrize("status", [200, 403, 502])
def test_an_answer_with_an_error_header_fails(
    transport: FakeTransport, status: int
) -> None:
    """An x-brd-error at any status fails with the HTTP status and the error."""
    transport.reply((status, {"x-brd-error": "invalid api key"}, b"{}"))

    error = _failure()

    assert str(error) == (
        f"POST /request answered {status} from Bright Data: invalid api key"
    )
    assert error.status == status


def test_an_error_header_outweighs_a_target_status(
    transport: FakeTransport,
) -> None:
    """An answer with both x-brd-error and x-brd-status-code fails."""
    transport.reply(
        (502, {"x-brd-error": "unlock failed", "x-brd-status-code": "404"}, b"")
    )

    assert str(_failure()) == (
        "POST /request answered 502 from Bright Data: unlock failed"
    )


@pytest.mark.parametrize(
    ("headers", "suffix"),
    [
        ({"x-brd-error-code": "zone_not_found"}, " (zone_not_found)"),
        ({"x-brd-err-code": "auth_failed"}, " (auth_failed)"),
        (
            {"x-brd-error-code": "first", "x-brd-err-code": "second"},
            " (first)",
        ),
        ({"x-brd-error-code": "", "x-brd-err-code": "second"}, " (second)"),
        ({}, ""),
    ],
)
def test_an_error_code_follows_the_error(
    transport: FakeTransport, headers: dict[str, str], suffix: str
) -> None:
    """The reason adds the error code, from x-brd-error-code or else x-brd-err-code."""
    transport.reply((403, {"x-brd-error": "zone not found", **headers}, b""))

    assert str(_failure()) == (
        f"POST /request answered 403 from Bright Data: zone not found{suffix}"
    )


def test_each_error_header_value_is_cut_to_200_characters(
    transport: FakeTransport,
) -> None:
    """The error and its code each hold at most their first 200 characters."""
    headers = {"x-brd-error": "e" * 300, "x-brd-error-code": "c" * 300}
    transport.reply((400, headers, b""))

    assert str(_failure()) == (
        f"POST /request answered 400 from Bright Data: {'e' * 200} ({'c' * 200})"
    )


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 500, 502, 503])
def test_a_non_2xx_without_a_target_status_fails_with_its_body(
    transport: FakeTransport, clock: FakeClock, status: int
) -> None:
    """A non-2xx with no usable x-brd-status-code fails, and is sent once."""
    transport.reply((status, {}, b"no"))

    error = _failure()

    assert str(error) == f"POST /request answered {status}: no"
    assert error.status == status
    assert len(transport.seen) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("header", ["99", "600", "abc", ""])
def test_a_non_2xx_with_an_unusable_target_status_fails(
    transport: FakeTransport, header: str
) -> None:
    """A non-2xx whose x-brd-status-code does not parse fails like any other."""
    transport.reply((502, {"x-brd-status-code": header}, b"no"))

    assert str(_failure()) == "POST /request answered 502: no"


def test_a_failure_names_200_characters_of_its_body(
    transport: FakeTransport,
) -> None:
    """The failure reason holds the first 200 characters of the body."""
    transport.reply((400, {}, b"x" * 300))

    assert str(_failure()) == f"POST /request answered 400: {'x' * 200}"


def test_a_failure_body_is_decoded_with_replacement(
    transport: FakeTransport,
) -> None:
    """A body that is not UTF-8 shows a replacement character for each bad byte."""
    transport.reply((400, {}, b"a\xffb"))

    assert str(_failure()) == "POST /request answered 400: a�b"


def test_a_request_with_no_answer_names_the_error(transport: FakeTransport) -> None:
    """A transport failure fails with the URL error's text and no status."""
    transport.failure = urllib.error.URLError("refused")

    error = _failure()

    assert str(error) == "POST /request failed: <urlopen error refused>"
    assert error.status is None
    assert len(transport.seen) == 1


@pytest.mark.parametrize("status", [200, 500])
def test_an_answer_whose_body_never_arrives_names_the_error(
    transport: FakeTransport, status: int
) -> None:
    """A body read that times out fails as a request that got no answer."""
    transport.reply((status, {}, StalledBody()))

    error = _failure()

    assert str(error) == "POST /request failed: timed out"
    assert error.status is None


@pytest.mark.parametrize(
    "wire",
    [
        b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc",
        b"HTTP/1.1 500 Server Error\r\nContent-Length: 10\r\n\r\nabc",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n",
    ],
)
def test_an_answer_whose_body_breaks_off_names_the_error(
    transport: FakeTransport, wire: bytes
) -> None:
    """A body that ends short of its length fails as a request that failed.

    The wire bytes go through http.client, which returns a short body without
    an error when its length is declared and the read has a size.
    """
    transport.reply(wire)

    error = _failure()

    assert str(error).startswith("POST /request failed: IncompleteRead(3 bytes read")
    assert error.status is None


def test_an_answer_read_whole_from_the_wire_is_returned(
    transport: FakeTransport,
) -> None:
    """A body that fills its declared length is returned."""
    transport.reply(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")

    assert api.request(BODY, deadline=FAR) == api.Answer(200, b"abc", cut=False)


@pytest.mark.parametrize("length", ["abc", "", "-3", "²"])
def test_a_length_header_that_is_not_a_count_is_ignored(
    transport: FakeTransport, length: str
) -> None:
    """A Content-Length that is not a count of bytes does not fail the answer."""
    transport.reply((200, {"Content-Length": length}, b"ok"))

    assert api.request(BODY, deadline=FAR).body == b"ok"


def test_a_body_over_the_limit_from_the_wire_is_cut(
    transport: FakeTransport,
) -> None:
    """A declared length past the limit still gives a cut body, not a failure."""
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {LIMIT + 10}\r\n\r\n".encode()
    transport.reply(head + b"x" * (LIMIT + 10))

    answer = api.request(BODY, deadline=FAR)

    assert len(answer.body) == LIMIT
    assert answer.cut is True


def test_a_request_times_out_at_the_time_left_with_no_cap(
    transport: FakeTransport,
) -> None:
    """The socket timeout is the time left before the deadline, past 30 seconds."""
    api.request(BODY, deadline=START + 170)

    [request] = transport.seen
    assert request.timeout == 170


@pytest.mark.parametrize("deadline", [START, START - 1])
def test_no_request_starts_once_its_deadline_has_passed(
    transport: FakeTransport, deadline: float
) -> None:
    """A request whose deadline has come fails before anything is sent."""
    error = _failure(deadline)

    assert str(error) == "POST /request was not sent: its deadline has passed"
    assert error.status is None
    assert transport.seen == []


def test_a_redirect_is_not_followed(transport: FakeTransport) -> None:
    """A 302 fails with its status and body, and no second request goes out."""
    transport.reply((302, {"Location": "https://elsewhere.example/"}, b"moved"))

    error = _failure()

    assert str(error) == "POST /request answered 302: moved"
    assert error.status == 302
    assert [request.full_url for request in transport.seen] == [URL]


def test_a_429_is_retried_after_half_a_second(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A 429 is sent again after 0.5 seconds, until another answer comes."""
    transport.reply(
        (429, {"Retry-After": "1"}, b"slow down"),
        (200, {}, b"# Page"),
    )

    assert api.request(BODY, deadline=FAR).body == b"# Page"
    assert clock.sleeps == [0.5]
    assert len(transport.seen) == 2


def test_a_429_with_an_error_header_is_retried(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A 429 that carries x-brd-error is a failure, and is sent again."""
    transport.reply(
        (429, {"x-brd-error": "rate limit"}, b""),
        (200, {}, b"ok"),
    )

    assert api.request(BODY, deadline=FAR).body == b"ok"
    assert clock.sleeps == [0.5]


def test_retry_sleeps_double_up_to_8_seconds(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """Each sleep doubles the one before it, up to 8 seconds."""
    transport.reply(*[(429, {}, b"busy")] * 7, (200, {}, b"{}"))

    api.request(BODY, deadline=FAR)

    assert clock.sleeps == [0.5, 1, 2, 4, 8, 8, 8]


def test_retry_stops_when_the_next_sleep_would_pass_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """The last answer's failure is raised once the next sleep would pass it."""
    transport.reply((429, {}, b"slow down"))

    error = _failure(START + 3.75)

    assert str(error) == "POST /request answered 429: slow down"
    assert error.status == 429
    assert clock.sleeps == [0.5, 1, 2]
    assert transport.timeouts == [3.75, 3.25, 2.25, 0.25]


def test_retry_stops_when_the_next_sleep_would_end_at_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A sleep that would end exactly at the deadline is not taken."""
    transport.reply((429, {}, b"slow down"))

    error = _failure(START + 1.5)

    assert str(error) == "POST /request answered 429: slow down"
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("token", [None, "", " \n"])
def test_a_missing_key_is_refused_before_any_request(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """An unset, empty, or blank BRIGHTDATA_API_KEY is refused before any request."""
    if token is None:
        monkeypatch.delenv("BRIGHTDATA_API_KEY")
    else:
        monkeypatch.setenv("BRIGHTDATA_API_KEY", token)

    with pytest.raises(RefusalError, match=r"^BRIGHTDATA_API_KEY is not set$"):
        api.request(BODY, deadline=FAR)

    assert transport.seen == []


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f" {TOKEN}\r\n"])
def test_the_space_around_the_key_is_stripped(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A key stored with space around it is sent without that space."""
    monkeypatch.setenv("BRIGHTDATA_API_KEY", token)

    api.request(BODY, deadline=FAR)

    [request] = transport.seen
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "token",
    [f"{TOKEN}\r\nX: y", f"{TOKEN} x", f"{TOKEN}\x7f", f"{TOKEN}é"],
)
def test_a_key_outside_visible_ascii_is_refused_unquoted(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A key holding a character other than visible ASCII is refused unquoted."""
    monkeypatch.setenv("BRIGHTDATA_API_KEY", token)

    with pytest.raises(RefusalError) as raised:
        api.request(BODY, deadline=FAR)

    assert str(raised.value) == (
        "BRIGHTDATA_API_KEY holds a character that is not visible ASCII"
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    "reply",
    [
        (200, {"x-brd-error": "bad"}, f"{TOKEN} {SECRET_TEXT}".encode()),
        (200, {}, StalledBody()),
        (401, {}, b"bad key"),
        (429, {}, b"busy"),
    ],
)
def test_no_failure_reason_quotes_the_key(
    transport: FakeTransport, reply: Reply
) -> None:
    """Whatever the failure, its reason holds neither the key nor a 2xx body."""
    transport.reply(reply)

    error = _failure(START + 1)

    assert TOKEN not in str(error)
    assert SECRET_TEXT not in str(error)

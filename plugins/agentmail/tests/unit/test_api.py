import http
import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest
from agentmail_plugin import api
from agentmail_plugin.errors import ApiError, RefusalError

BASE = "https://api.agentmail.to/v0"
TOKEN = "unit-agentmail-key"
SECRET_TEXT = "unit-secret-9f8e7d"
INBOX = "agent@agentmail.to"
INBOXES = "/inboxes"
THREADS = f"/inboxes/{INBOX}/threads"
NOT_FOUND = b'{"name":"NotFoundError","message":"not found"}'
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
START = 1000.0
FAR = START + 600

type Answer = tuple[int, dict[str, str], bytes | io.RawIOBase]


class StalledBody(io.RawIOBase):
    """A body stream that times out on its first read."""

    def readable(self) -> bool:
        """Report that the stream is readable."""
        return True

    def readinto(self, buffer: memoryview) -> int:
        """Time out instead of filling buffer."""
        raise TimeoutError("timed out")


class FakeTransport(urllib.request.HTTPSHandler):
    """An HTTPS handler that answers from a table and records each request."""

    def __init__(self) -> None:
        """Start with no answers, no requests, and no failure."""
        super().__init__()
        self.answers: dict[tuple[str, str], list[Answer]] = {}
        self.seen: list[urllib.request.Request] = []
        self.timeouts: list[float] = []
        self.failure: urllib.error.URLError | None = None

    def answer(self, method: str, url: str, *answers: Answer) -> None:
        """Answer method on url with answers in turn, repeating the last."""
        self.answers[(method, url)] = list(answers)

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        """Record req, then raise the failure or send its next answer, or 404."""
        self.seen.append(req)
        # One request object can be sent again, so its timeout is read now.
        self.timeouts.append(req.timeout)
        if self.failure is not None:
            raise self.failure
        queue = self.answers.get(
            (req.get_method(), req.full_url), [(404, {}, NOT_FOUND)]
        )
        status, headers, body = queue.pop(0) if len(queue) > 1 else queue[0]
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
    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: build_opener(*handlers, fake),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTMAIL_API_KEY", TOKEN)
    return fake


def _failure(method: str, path: str, **options: object) -> ApiError:
    """Return the ApiError a request fails with."""
    with pytest.raises(ApiError) as raised:
        api.request(method, path, deadline=FAR, **options)
    return raised.value


def test_the_constants() -> None:
    """The API base URL and the credential's variable are fixed values."""
    assert api.BASE_URL == BASE
    assert api.CREDENTIAL_ENV_NAME == "AGENTMAIL_API_KEY"


@pytest.mark.parametrize("status", [200, 201])
def test_request_returns_the_decoded_body_of_a_2xx(
    transport: FakeTransport, status: int
) -> None:
    """A 2xx answer with a JSON object body returns that object."""
    transport.answer("GET", f"{BASE}{INBOXES}", (status, {}, b'{"inboxes": []}'))

    assert api.request("GET", INBOXES, deadline=FAR) == {"inboxes": []}


def test_a_get_carries_exactly_the_key_headers_and_no_body(
    transport: FakeTransport,
) -> None:
    """A GET carries the key, Accept, and User-Agent headers, and nothing else."""
    transport.answer("GET", f"{BASE}{INBOXES}", (200, {}, b"{}"))

    api.request("GET", INBOXES, deadline=FAR)

    [request] = transport.seen
    assert request.get_method() == "GET"
    assert request.full_url == f"{BASE}{INBOXES}"
    assert request.data is None
    assert request.headers == {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-agent": "agent-proxy-agentmail-plugin",
    }


def test_a_body_is_sent_as_json_with_its_content_type(
    transport: FakeTransport,
) -> None:
    """A request with a body sends it as JSON and names its content type."""
    body = {"to": ["operator@example.com"], "subject": "Hi", "text": "Hello"}
    path = f"/inboxes/{INBOX}/messages/send"
    transport.answer("POST", f"{BASE}{path}", (200, {}, b"{}"))

    api.request("POST", path, deadline=FAR, body=body)

    [request] = transport.seen
    assert request.get_method() == "POST"
    assert json.loads(request.data) == body
    assert request.headers == {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-agent": "agent-proxy-agentmail-plugin",
        "Content-type": "application/json",
    }


def test_a_query_is_encoded_onto_the_url(transport: FakeTransport) -> None:
    """A string and an integer value are urlencoded after a question mark."""
    url = f"{BASE}{THREADS}?limit=20&page_token=a+b%26c"
    transport.answer("GET", url, (200, {}, b"{}"))

    api.request(
        "GET",
        THREADS,
        deadline=FAR,
        query={"limit": 20, "page_token": "a b&c"},
    )

    [request] = transport.seen
    assert request.full_url == url


def test_a_list_query_value_is_encoded_as_repeated_parameters(
    transport: FakeTransport,
) -> None:
    """A list of strings becomes one parameter per string."""
    url = f"{BASE}{THREADS}?labels=a&labels=b+c"
    transport.answer("GET", url, (200, {}, b"{}"))

    api.request("GET", THREADS, deadline=FAR, query={"labels": ["a", "b c"]})

    [request] = transport.seen
    assert request.full_url == url


def test_a_failure_reason_names_the_path_without_its_query(
    transport: FakeTransport,
) -> None:
    """The reason names the encoded path the caller gave, not the query on it."""
    path = f"/inboxes/{INBOX}/messages/%3Cid@host%3E"

    error = _failure("GET", path, query={"limit": 1})

    assert str(error) == f"GET {path} answered 404: {NOT_FOUND.decode()}"


def test_a_request_times_out_after_30_seconds_with_time_to_spare(
    transport: FakeTransport,
) -> None:
    """A request well before its deadline gets the full 30-second timeout."""
    transport.answer("GET", f"{BASE}{INBOXES}", (200, {}, b"{}"))

    api.request("GET", INBOXES, deadline=FAR)

    [request] = transport.seen
    assert request.timeout == 30


def test_a_request_times_out_at_its_deadline(transport: FakeTransport) -> None:
    """A request less than 30 seconds before its deadline times out at it."""
    transport.answer("GET", f"{BASE}{INBOXES}", (200, {}, b"{}"))

    api.request("GET", INBOXES, deadline=START + 12.5)

    [request] = transport.seen
    assert request.timeout == 12.5


@pytest.mark.parametrize("deadline", [START, START - 1])
def test_no_request_starts_once_its_deadline_has_passed(
    transport: FakeTransport, deadline: float
) -> None:
    """A request whose deadline has come fails before anything is sent."""
    with pytest.raises(ApiError) as raised:
        api.request("GET", INBOXES, deadline=deadline)

    assert str(raised.value) == f"GET {INBOXES} was not sent: its deadline has passed"
    assert raised.value.status is None
    assert transport.seen == []


def test_a_redirect_is_not_followed(transport: FakeTransport) -> None:
    """A 302 fails with its status and body, and no second request goes out."""
    moved = "https://elsewhere.example/v0"
    transport.answer("GET", f"{BASE}{INBOXES}", (302, {"Location": moved}, b"moved"))
    transport.answer("GET", moved, (200, {}, b"{}"))

    error = _failure("GET", INBOXES)

    assert str(error) == f"GET {INBOXES} answered 302: moved"
    assert [request.full_url for request in transport.seen] == [f"{BASE}{INBOXES}"]


@pytest.mark.parametrize("status", [301, 400, 404, 423, 500, 503])
def test_a_failed_answer_other_than_429_names_its_status_and_is_not_retried(
    transport: FakeTransport, clock: FakeClock, status: int
) -> None:
    """A non-2xx answer that is not a 429 fails with its status and body, once."""
    transport.answer("POST", f"{BASE}{INBOXES}", (status, {}, b"no"))

    error = _failure("POST", INBOXES, body={})

    assert str(error) == f"POST {INBOXES} answered {status}: no"
    assert error.status == status
    assert len(transport.seen) == 1
    assert clock.sleeps == []


def test_a_failed_answer_names_200_characters_of_its_body(
    transport: FakeTransport,
) -> None:
    """The failure reason holds the first 200 characters of the body."""
    transport.answer("GET", f"{BASE}{INBOXES}", (400, {}, b"x" * 300))

    error = _failure("GET", INBOXES)

    assert str(error) == f"GET {INBOXES} answered 400: {'x' * 200}"


def test_a_request_with_no_answer_names_the_error(transport: FakeTransport) -> None:
    """A transport failure fails with the URL error's text and no status."""
    transport.failure = urllib.error.URLError("refused")

    error = _failure("GET", INBOXES)

    assert str(error) == f"GET {INBOXES} failed: <urlopen error refused>"
    assert error.status is None
    assert len(transport.seen) == 1


@pytest.mark.parametrize("status", [200, 500])
def test_an_answer_whose_body_never_arrives_names_the_error(
    transport: FakeTransport, status: int
) -> None:
    """A body read that times out fails as a request that got no answer."""
    transport.answer("GET", f"{BASE}{INBOXES}", (status, {}, StalledBody()))

    error = _failure("GET", INBOXES)

    assert str(error) == f"GET {INBOXES} failed: timed out"


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b"not json",
        b"\xff",
        b"",
        f'["{SECRET_TEXT}"]'.encode(),
        f'{{"text": "{SECRET_TEXT}"'.encode(),
    ],
)
def test_a_2xx_body_that_is_not_a_json_object_is_refused_unquoted(
    transport: FakeTransport, body: bytes
) -> None:
    """A 2xx body that is not a JSON object fails, quoting nothing of the body."""
    transport.answer("POST", f"{BASE}{INBOXES}", (200, {}, body))

    error = _failure("POST", INBOXES, body={})

    assert str(error) == f"POST {INBOXES} answered a body that is not a JSON object"
    assert error.status is None


def test_a_429_is_retried_after_half_a_second(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A 429 is sent again after 0.5 seconds, until a 2xx comes."""
    transport.answer(
        "GET",
        f"{BASE}{INBOXES}",
        (429, {"Retry-After": "1"}, b"slow down"),
        (200, {}, b'{"inboxes": []}'),
    )

    assert api.request("GET", INBOXES, deadline=FAR) == {"inboxes": []}
    assert clock.sleeps == [0.5]
    assert len(transport.seen) == 2


def test_retry_sleeps_double_up_to_8_seconds(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """Each sleep doubles the one before it, up to 8 seconds."""
    transport.answer(
        "GET", f"{BASE}{INBOXES}", *[(429, {}, b"busy")] * 7, (200, {}, b"{}")
    )

    api.request("GET", INBOXES, deadline=FAR)

    assert clock.sleeps == [0.5, 1, 2, 4, 8, 8, 8]


def test_retry_stops_when_the_next_sleep_would_pass_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """The last answer's failure is raised once the next sleep would pass it."""
    transport.answer("GET", f"{BASE}{INBOXES}", (429, {}, b"slow down"))

    with pytest.raises(ApiError) as raised:
        api.request("GET", INBOXES, deadline=START + 3.75)

    assert str(raised.value) == f"GET {INBOXES} answered 429: slow down"
    assert raised.value.status == 429
    assert clock.sleeps == [0.5, 1, 2]
    assert transport.timeouts == [3.75, 3.25, 2.25, 0.25]


def test_retry_stops_when_the_next_sleep_would_end_at_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A sleep that would end exactly at the deadline is not taken."""
    transport.answer("GET", f"{BASE}{INBOXES}", (429, {}, b"slow down"))

    with pytest.raises(ApiError) as raised:
        api.request("GET", INBOXES, deadline=START + 1.5)

    assert str(raised.value) == f"GET {INBOXES} answered 429: slow down"
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("token", [None, "", " \n"])
def test_a_missing_key_is_refused_before_any_request(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """An unset, empty, or blank AGENTMAIL_API_KEY is refused before any request."""
    if token is None:
        monkeypatch.delenv("AGENTMAIL_API_KEY")
    else:
        monkeypatch.setenv("AGENTMAIL_API_KEY", token)

    with pytest.raises(RefusalError, match=r"^AGENTMAIL_API_KEY is not set$"):
        api.request("GET", INBOXES, deadline=FAR)

    assert transport.seen == []


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f" {TOKEN}\r\n"])
def test_the_space_around_the_key_is_stripped(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A key stored with space around it is sent without that space."""
    monkeypatch.setenv("AGENTMAIL_API_KEY", token)
    transport.answer("GET", f"{BASE}{INBOXES}", (200, {}, b"{}"))

    api.request("GET", INBOXES, deadline=FAR)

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
    monkeypatch.setenv("AGENTMAIL_API_KEY", token)

    with pytest.raises(RefusalError) as raised:
        api.request("GET", INBOXES, deadline=FAR)

    assert str(raised.value) == (
        "AGENTMAIL_API_KEY holds a character that is not visible ASCII"
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    "answer",
    [
        (200, {}, f'["{TOKEN}", "{SECRET_TEXT}"]'.encode()),
        (200, {}, StalledBody()),
        (401, {}, b'{"message": "bad key"}'),
        (429, {}, b"busy"),
    ],
)
def test_no_failure_reason_quotes_the_key(
    transport: FakeTransport, answer: Answer
) -> None:
    """Whatever the failure, its reason holds neither the key nor a 2xx body."""
    transport.answer("GET", f"{BASE}{INBOXES}", answer)

    with pytest.raises(ApiError) as raised:
        api.request("GET", INBOXES, deadline=START + 1)

    assert TOKEN not in str(raised.value)
    assert SECRET_TEXT not in str(raised.value)


@pytest.mark.parametrize(
    ("value", "segment"),
    [
        ("agent@agentmail.to", "agent@agentmail.to"),
        ("<id@host>", "%3Cid@host%3E"),
        ("a/b", "a%2Fb"),
        ("thd-1_x.y", "thd-1_x.y"),
        ("a b?c#d%e", "a%20b%3Fc%23d%25e"),
        ("...", "..."),
    ],
)
def test_path_segment_encodes_everything_but_at_signs(value: str, segment: str) -> None:
    """A value is percent-encoded so it stays one path segment; '@' stays."""
    assert api.path_segment(value) == segment


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_path_segment_refuses_an_empty_or_dot_segment(value: str) -> None:
    """An empty value, '.', and '..' cannot be one path segment."""
    with pytest.raises(RefusalError) as raised:
        api.path_segment(value)

    assert str(raised.value) == f"'{value}' cannot be a path segment"

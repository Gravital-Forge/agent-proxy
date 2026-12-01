import http
import io
import json
import urllib.error
import urllib.request
import urllib.response
from email.message import Message

import pytest
from neon_plugin import api
from neon_plugin.errors import ApiError, RefusalError

BASE = "https://console.neon.tech/api/v2"
TOKEN = "unit-neon-key"
PASSWORD = "unit-password-9f8e7d"
PROJECT = "/projects/example-project-123456"
BRANCHES = f"{PROJECT}/branches"
NOT_FOUND = b'{"code":"","message":"not found"}'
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
    """Put a FakeTransport in every opener, clear the proxies, and set NEON_API_KEY."""
    fake = FakeTransport()
    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: build_opener(*handlers, fake),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEON_API_KEY", TOKEN)
    return fake


def _failure(method: str, path: str, **options: object) -> ApiError:
    """Return the ApiError a request fails with."""
    with pytest.raises(ApiError) as raised:
        api.request(method, path, deadline=FAR, **options)
    return raised.value


def test_the_constants() -> None:
    """The API base URL and the credential's variable are fixed values."""
    assert api.BASE_URL == BASE
    assert api.CREDENTIAL_ENV_NAME == "NEON_API_KEY"


@pytest.mark.parametrize("status", [200, 201])
def test_request_returns_the_decoded_body_of_a_2xx(
    transport: FakeTransport, status: int
) -> None:
    """A 2xx answer with a JSON object body returns that object."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (status, {}, b'{"branches": []}'))

    assert api.request("GET", BRANCHES, deadline=FAR) == {"branches": []}


def test_a_get_carries_exactly_the_key_headers_and_no_body(
    transport: FakeTransport,
) -> None:
    """A GET carries the key, Accept, and User-Agent headers, and nothing else."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (200, {}, b"{}"))

    api.request("GET", BRANCHES, deadline=FAR)

    [request] = transport.seen
    assert request.get_method() == "GET"
    assert request.full_url == f"{BASE}{BRANCHES}"
    assert request.data is None
    assert request.headers == {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-agent": "agent-proxy-neon-plugin",
    }


def test_a_body_is_sent_as_json_with_its_content_type(
    transport: FakeTransport,
) -> None:
    """A request with a body sends it as JSON and names its content type."""
    body = {"branch": {"parent_id": "br-parent-1", "name": "run-x"}}
    transport.answer("POST", f"{BASE}{BRANCHES}", (201, {}, b"{}"))

    api.request("POST", BRANCHES, deadline=FAR, body=body)

    [request] = transport.seen
    assert request.get_method() == "POST"
    assert json.loads(request.data) == body
    assert request.headers == {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-agent": "agent-proxy-neon-plugin",
        "Content-type": "application/json",
    }


def test_a_delete_is_sent_with_its_method(transport: FakeTransport) -> None:
    """The method is the one the caller names."""
    transport.answer("DELETE", f"{BASE}{BRANCHES}/br-1", (200, {}, b"{}"))

    api.request("DELETE", f"{BRANCHES}/br-1", deadline=FAR)

    [request] = transport.seen
    assert request.get_method() == "DELETE"


def test_a_query_is_encoded_onto_the_url(transport: FakeTransport) -> None:
    """A query is urlencoded onto the path after a question mark."""
    url = f"{BASE}{PROJECT}/connection_uri?branch_id=br-1&role_name=a+b%26c"
    transport.answer("GET", url, (200, {}, b'{"uri": "x"}'))

    api.request(
        "GET",
        f"{PROJECT}/connection_uri",
        deadline=FAR,
        query={"branch_id": "br-1", "role_name": "a b&c"},
    )

    [request] = transport.seen
    assert request.full_url == url


def test_a_failure_reason_names_the_path_without_its_query(
    transport: FakeTransport,
) -> None:
    """The reason names the path the caller gave, not the query on it."""
    error = _failure("GET", BRANCHES, query={"search": "run-x"})

    assert str(error) == f"GET {BRANCHES} answered 404: {NOT_FOUND.decode()}"


def test_a_request_times_out_after_30_seconds_with_time_to_spare(
    transport: FakeTransport,
) -> None:
    """A request well before its deadline gets the full 30-second timeout."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (200, {}, b"{}"))

    api.request("GET", BRANCHES, deadline=FAR)

    [request] = transport.seen
    assert request.timeout == 30


def test_a_request_times_out_at_its_deadline(transport: FakeTransport) -> None:
    """A request less than 30 seconds before its deadline times out at it."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (200, {}, b"{}"))

    api.request("GET", BRANCHES, deadline=START + 12.5)

    [request] = transport.seen
    assert request.timeout == 12.5


@pytest.mark.parametrize("deadline", [START, START - 1])
def test_no_request_starts_once_its_deadline_has_passed(
    transport: FakeTransport, deadline: float
) -> None:
    """A request whose deadline has come fails before anything is sent."""
    with pytest.raises(ApiError) as raised:
        api.request("GET", BRANCHES, deadline=deadline)

    assert str(raised.value) == f"GET {BRANCHES} was not sent: its deadline has passed"
    assert raised.value.status is None
    assert transport.seen == []


def test_a_redirect_is_not_followed(transport: FakeTransport) -> None:
    """A 302 fails with its status and body, and no second request goes out."""
    moved = "https://elsewhere.example/api"
    transport.answer("GET", f"{BASE}{BRANCHES}", (302, {"Location": moved}, b"moved"))
    transport.answer("GET", moved, (200, {}, b"{}"))

    error = _failure("GET", BRANCHES)

    assert str(error) == f"GET {BRANCHES} answered 302: moved"
    assert [request.full_url for request in transport.seen] == [f"{BASE}{BRANCHES}"]


@pytest.mark.parametrize("status", [301, 400, 404, 500])
def test_a_failed_answer_names_its_status_and_body(
    transport: FakeTransport, status: int
) -> None:
    """A non-2xx answer that is not retried fails with its status and body."""
    transport.answer("POST", f"{BASE}{BRANCHES}", (status, {}, b"no"))

    error = _failure("POST", BRANCHES, body={})

    assert str(error) == f"POST {BRANCHES} answered {status}: no"
    assert error.status == status
    assert len(transport.seen) == 1


def test_a_failed_answer_names_200_characters_of_its_body(
    transport: FakeTransport,
) -> None:
    """The failure reason holds the first 200 characters of the body."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (400, {}, b"x" * 300))

    error = _failure("GET", BRANCHES)

    assert str(error) == f"GET {BRANCHES} answered 400: {'x' * 200}"


def test_a_request_with_no_answer_names_the_error(transport: FakeTransport) -> None:
    """A transport failure fails with the URL error's text and no status."""
    transport.failure = urllib.error.URLError("refused")

    error = _failure("GET", BRANCHES)

    assert str(error) == f"GET {BRANCHES} failed: <urlopen error refused>"
    assert error.status is None
    assert len(transport.seen) == 1


@pytest.mark.parametrize("status", [200, 500])
def test_an_answer_whose_body_never_arrives_names_the_error(
    transport: FakeTransport, status: int
) -> None:
    """A body read that times out fails as a request that got no answer."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (status, {}, StalledBody()))

    error = _failure("GET", BRANCHES)

    assert str(error) == f"GET {BRANCHES} failed: timed out"


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b"not json",
        b"\xff",
        b"",
        f'["{PASSWORD}"]'.encode(),
        f'{{"uri": "postgresql://app:{PASSWORD}@x/db"'.encode(),
    ],
)
def test_a_2xx_body_that_is_not_a_json_object_is_refused_unquoted(
    transport: FakeTransport, body: bytes
) -> None:
    """A 2xx body that is not a JSON object fails, quoting nothing of the body."""
    transport.answer("POST", f"{BASE}{BRANCHES}", (200, {}, body))

    error = _failure("POST", BRANCHES, body={})

    assert str(error) == f"POST {BRANCHES} answered a body that is not a JSON object"
    assert error.status is None


@pytest.mark.parametrize("status", [423, 429, 503])
def test_a_busy_answer_is_retried_after_half_a_second(
    transport: FakeTransport, clock: FakeClock, status: int
) -> None:
    """A 423, 429, or 503 is sent again after 0.5 seconds."""
    transport.answer(
        "DELETE",
        f"{BASE}{BRANCHES}/br-1",
        (status, {}, b"busy"),
        (200, {}, b'{"branch": {}}'),
    )

    assert api.request("DELETE", f"{BRANCHES}/br-1", deadline=FAR) == {"branch": {}}
    assert clock.sleeps == [0.5]
    assert len(transport.seen) == 2


def test_retry_sleeps_double_up_to_8_seconds(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """Each sleep doubles the one before it, up to 8 seconds."""
    transport.answer(
        "GET", f"{BASE}{BRANCHES}", *[(503, {}, b"busy")] * 7, (200, {}, b"{}")
    )

    api.request("GET", BRANCHES, deadline=FAR)

    assert clock.sleeps == [0.5, 1, 2, 4, 8, 8, 8]


def test_retry_stops_when_the_next_sleep_would_pass_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """The last answer's failure is raised once the next sleep would pass it."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (423, {}, b"locked"))

    with pytest.raises(ApiError) as raised:
        api.request("GET", BRANCHES, deadline=START + 3.75)

    assert str(raised.value) == f"GET {BRANCHES} answered 423: locked"
    assert raised.value.status == 423
    assert clock.sleeps == [0.5, 1, 2]
    assert transport.timeouts == [3.75, 3.25, 2.25, 0.25]


def test_retry_stops_when_the_next_sleep_would_end_at_the_deadline(
    transport: FakeTransport, clock: FakeClock
) -> None:
    """A sleep that would end exactly at the deadline is not taken."""
    transport.answer("GET", f"{BASE}{BRANCHES}", (429, {}, b"slow down"))

    with pytest.raises(ApiError) as raised:
        api.request("GET", BRANCHES, deadline=START + 1.5)

    assert str(raised.value) == f"GET {BRANCHES} answered 429: slow down"
    assert clock.sleeps == [0.5]


@pytest.mark.parametrize("token", [None, ""])
def test_a_missing_key_is_refused_before_any_request(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """A missing or empty NEON_API_KEY is refused before the request goes out."""
    if token is None:
        monkeypatch.delenv("NEON_API_KEY")
    else:
        monkeypatch.setenv("NEON_API_KEY", token)

    with pytest.raises(RefusalError, match=r"^NEON_API_KEY is not set$"):
        api.request("GET", BRANCHES, deadline=FAR)

    assert transport.seen == []


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f" {TOKEN}\r\n"])
def test_the_space_around_the_key_is_stripped(
    transport: FakeTransport, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A key stored with space around it is sent without that space."""
    monkeypatch.setenv("NEON_API_KEY", token)
    transport.answer("GET", f"{BASE}{BRANCHES}", (200, {}, b"{}"))

    api.request("GET", BRANCHES, deadline=FAR)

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
    monkeypatch.setenv("NEON_API_KEY", token)

    with pytest.raises(RefusalError) as raised:
        api.request("GET", BRANCHES, deadline=FAR)

    assert str(raised.value) == (
        "NEON_API_KEY holds a character that is not visible ASCII"
    )
    assert transport.seen == []


@pytest.mark.parametrize(
    "answer",
    [
        (200, {}, f'["{TOKEN}", "{PASSWORD}"]'.encode()),
        (200, {}, StalledBody()),
        (401, {}, b'{"message": "bad key"}'),
        (503, {}, b"busy"),
    ],
)
def test_no_failure_reason_quotes_the_key(
    transport: FakeTransport, answer: Answer
) -> None:
    """Whatever the failure, its reason holds neither the key nor a 2xx body."""
    transport.answer("GET", f"{BASE}{BRANCHES}", answer)

    with pytest.raises(ApiError) as raised:
        api.request("GET", BRANCHES, deadline=START + 1)

    assert TOKEN not in str(raised.value)
    assert PASSWORD not in str(raised.value)


@pytest.mark.parametrize("value", ["br-a1b2", "ep_x", "A", "01234-abc_DEF"])
def test_safe_path_segment_returns_a_safe_value(value: str) -> None:
    """A value of letters, digits, '_', and '-' comes back unchanged."""
    assert api.safe_path_segment(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a/b",
        "..",
        "a?b",
        "a#b",
        "a b",
        "a%2f",
        "a\n",
        "br-é",
        None,
        5,
        f"{PASSWORD}/",
    ],
)
def test_safe_path_segment_refuses_anything_else_unquoted(value: object) -> None:
    """Anything that could change a URL's path fails, quoting nothing of the answer."""
    with pytest.raises(ApiError) as raised:
        api.safe_path_segment(value)

    assert (
        str(raised.value) == "a Neon answer holds an id that is not safe in a URL path"
    )

import http
import io
import json
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from urllib.parse import urlencode

import pytest
from agent_proxy.plugins import ScriptAction, parse_manifest, schema_validator
from agentmail_plugin import actions, api

BASE = "https://api.agentmail.to/v0"
TOKEN = "unit-agentmail-key"
INBOX = "agent@agentmail.to"
OTHER_INBOX = "ops@agentmail.to"
INBOX_PATH = f"/inboxes/{INBOX}"
SEND_PATH = f"{INBOX_PATH}/messages/send"
MESSAGE_ID = "<m-1@example.test>"
MESSAGE_PATH = f"{INBOX_PATH}/messages/%3Cm-1@example.test%3E"
REPLY_PATH = f"{MESSAGE_PATH}/reply"
THREADS_PATH = f"{INBOX_PATH}/threads"
THREAD_PATH = f"{THREADS_PATH}/thd-1"
OPERATOR = "operator@example.com"
TEAMMATE = "dev@team.example.test"
STRANGER = "stranger@elsewhere.test"
SENT = {"message_id": "<m-2@agentmail.to>", "thread_id": "thd-1"}
START = 1000.0
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
MANIFEST_PATH = Path(__file__).parents[2] / "manifest.json"
OUTPUT_SCHEMAS = {
    name: action.output_schema
    for name, action in parse_manifest(MANIFEST_PATH.read_bytes()).actions.items()
    if isinstance(action, ScriptAction)
}
SEND = {"inbox": INBOX, "to": [OPERATOR], "subject": "Report", "text": "All green"}
REPLY = {"inbox": INBOX, "message_id": MESSAGE_ID, "text": "Thanks"}
THREAD = {
    "thread_id": "thd-1",
    "subject": "Report",
    "preview": "All green",
    "last_message_id": MESSAGE_ID,
    "timestamp": "2026-12-09T10:00:00Z",
    "senders": [OPERATOR],
    "recipients": [INBOX],
    "labels": ["received"],
    "message_count": 2,
}
MESSAGE = {
    "message_id": MESSAGE_ID,
    "from": f"Operator <{OPERATOR}>",
    "subject": "Report",
    "timestamp": "2026-12-09T10:00:00Z",
    "text": "All green",
    "extracted_text": "All green",
    "to": [INBOX],
    "cc": [],
    "labels": ["received"],
}

type Body = dict[str, object] | bytes
type Answer = tuple[int, Body]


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


class FakeAgentMail(urllib.request.HTTPSHandler):
    """An HTTPS handler that answers from a table and records each request."""

    def __init__(self) -> None:
        """Start with no answers and no requests."""
        super().__init__()
        self.answers: dict[tuple[str, str], list[Answer]] = {}
        self.seen: list[tuple[str, str]] = []
        self.bodies: list[object] = []

    def answer(self, method: str, path: str, *answers: Answer) -> None:
        """Answer method on path, query included, with answers in turn.

        The last answer repeats.
        """
        self.answers[(method, path)] = list(answers)

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        """Record req, then send its next answer, or a 404."""
        path = req.full_url.removeprefix(BASE)
        self.seen.append((req.get_method(), path))
        self.bodies.append(None if req.data is None else json.loads(req.data))
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        queue = self.answers.get(
            (req.get_method(), path), [(404, {"name": "NotFoundError"})]
        )
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        response = urllib.response.addinfourl(
            io.BytesIO(raw), Message(), req.full_url, status
        )
        # urllib's error processor reads the reason phrase from msg.
        response.msg = http.HTTPStatus(status).phrase
        return response


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Put a FakeClock in place of the HTTP layer's clock and sleep."""
    fake = FakeClock()
    monkeypatch.setattr(api, "clock", fake.monotonic)
    monkeypatch.setattr(api, "sleep", fake.sleep)
    return fake


@pytest.fixture
def agentmail(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> FakeAgentMail:
    """Put a FakeAgentMail in every opener, and set the grant's env and the key."""
    fake = FakeAgentMail()
    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: build_opener(*handlers, fake),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTMAIL_API_KEY", TOKEN)
    monkeypatch.setenv("AGENTMAIL_INBOXES", f"{INBOX}, Ops@AgentMail.to")
    monkeypatch.setenv("AGENTMAIL_RECIPIENTS", f"{OPERATOR},*@team.example.test")
    return fake


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    """Run the action, and check its result against the manifest's output_schema."""
    result = actions.run_script(name, json.dumps(arguments).encode())
    assert schema_validator(OUTPUT_SCHEMAS[name]).is_valid(result)
    return result


def _success(**data: object) -> dict[str, object]:
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def _failure(stderr: str) -> dict[str, object]:
    return {"exit_code": 1, "stdout": "", "stderr": f"{stderr}\n"}


def _refusal(stderr: str) -> dict[str, object]:
    return {
        "exit_code": 2,
        "stdout": "",
        "stderr": f"agentmail plugin refused: {stderr}\n",
    }


def _inboxes_page(token: str | None = None) -> str:
    query: dict[str, object] = {"limit": 100}
    if token is not None:
        query["page_token"] = token
    return f"/inboxes?{urlencode(query)}"


def _with(path: str, **query: object) -> str:
    return f"{path}?{urlencode(query, doseq=True)}"


def _serve_original(agentmail: FakeAgentMail, **members: object) -> None:
    """Answer the reply's GET with the original message, and its POST with SENT."""
    agentmail.answer("GET", MESSAGE_PATH, (200, {**MESSAGE, **members}))
    agentmail.answer("POST", REPLY_PATH, (200, SENT))


def test_the_actions_are_the_five() -> None:
    """ACTIONS names exactly the five AgentMail actions."""
    assert set(actions.ACTIONS) == {
        "inbox_list",
        "message_send",
        "message_reply",
        "thread_list",
        "thread_get",
    }


def test_inbox_list_returns_only_the_granted_inboxes(agentmail: FakeAgentMail) -> None:
    """Inboxes outside the grant, malformed entries, and stray members are dropped."""
    agentmail.answer(
        "GET",
        _inboxes_page(),
        (
            200,
            {
                "inboxes": [
                    {"inbox_id": "other@agentmail.to", "email": "other@agentmail.to"},
                    {"inbox_id": INBOX, "email": INBOX, "display_name": "Agent"},
                    "ops@agentmail.to",
                    {"email": OTHER_INBOX},
                    {"inbox_id": 7, "email": OTHER_INBOX},
                ],
                "count": 5,
            },
        ),
    )

    assert _call("inbox_list", {}) == _success(
        inboxes=[{"inbox_id": INBOX, "email": INBOX, "display_name": "Agent"}]
    )
    assert agentmail.seen == [("GET", _inboxes_page())]
    assert agentmail.bodies == [None]


def test_inbox_list_matches_an_email_of_another_case(agentmail: FakeAgentMail) -> None:
    """An inbox whose email, not its id, equals an entry's, in any case, is kept."""
    listed = {"inbox_id": "inb-ops-1", "email": "OPS@agentmail.to"}
    agentmail.answer("GET", _inboxes_page(), (200, {"inboxes": [listed]}))

    assert _call("inbox_list", {}) == _success(inboxes=[listed])


@pytest.mark.parametrize(
    ("member", "value"), [("email", 7), ("display_name", None), ("display_name", [])]
)
def test_inbox_list_drops_a_mistyped_member(
    agentmail: FakeAgentMail, member: str, value: object
) -> None:
    """An email or display_name that is not a string is left out."""
    listed = {"inbox_id": INBOX, "email": INBOX, "display_name": "Agent"}
    agentmail.answer(
        "GET", _inboxes_page(), (200, {"inboxes": [{**listed, member: value}]})
    )
    expected = {key: value for key, value in listed.items() if key != member}

    assert _call("inbox_list", {}) == _success(inboxes=[expected])


def test_inbox_list_follows_each_page_token_until_none(
    agentmail: FakeAgentMail,
) -> None:
    """A page with a next_page_token is followed by the page it names."""
    agentmail.answer(
        "GET",
        _inboxes_page(),
        (200, {"inboxes": [{"inbox_id": INBOX}], "next_page_token": "p-2"}),
    )
    agentmail.answer("GET", _inboxes_page("p-2"), (200, {"inboxes": []}))

    assert _call("inbox_list", {}) == _success(inboxes=[{"inbox_id": INBOX}])
    assert agentmail.seen == [("GET", _inboxes_page()), ("GET", _inboxes_page("p-2"))]


def test_inbox_list_stops_once_every_granted_inbox_is_found(
    agentmail: FakeAgentMail,
) -> None:
    """A page that holds the last granted inbox ends the listing."""
    agentmail.answer(
        "GET",
        _inboxes_page(),
        (200, {"inboxes": [{"inbox_id": INBOX}], "next_page_token": "p-2"}),
    )
    agentmail.answer(
        "GET",
        _inboxes_page("p-2"),
        (200, {"inboxes": [{"inbox_id": OTHER_INBOX}], "next_page_token": "p-3"}),
    )

    assert _call("inbox_list", {}) == _success(
        inboxes=[{"inbox_id": INBOX}, {"inbox_id": OTHER_INBOX}]
    )
    assert agentmail.seen == [("GET", _inboxes_page()), ("GET", _inboxes_page("p-2"))]


def test_inbox_list_stops_after_20_pages(agentmail: FakeAgentMail) -> None:
    """A listing that never ends and never finds the grant stops at 20 pages."""
    agentmail.answer(
        "GET", _inboxes_page(), (200, {"inboxes": [], "next_page_token": "p-1"})
    )
    for page in range(1, 25):
        agentmail.answer(
            "GET",
            _inboxes_page(f"p-{page}"),
            (200, {"inboxes": [], "next_page_token": f"p-{page + 1}"}),
        )

    assert _call("inbox_list", {}) == _success(inboxes=[])
    assert len(agentmail.seen) == 20
    assert agentmail.seen[-1] == ("GET", _inboxes_page("p-19"))


@pytest.mark.parametrize("answer", [{}, {"inboxes": {"inbox_id": INBOX}}])
def test_inbox_list_of_an_answer_with_no_inboxes_list_fails(
    agentmail: FakeAgentMail, answer: dict[str, object]
) -> None:
    """An answer without an inboxes list fails the call."""
    agentmail.answer("GET", _inboxes_page(), (200, answer))

    assert _call("inbox_list", {}) == _failure(
        "GET /inboxes answered inboxes that are not a list"
    )


def test_send_posts_the_message_and_returns_its_ids(agentmail: FakeAgentMail) -> None:
    """A send posts to, subject, and text, and no member the caller left out."""
    agentmail.answer("POST", SEND_PATH, (200, {**SENT, "extra": 1}))

    assert _call("message_send", SEND) == _success(**SENT)
    assert agentmail.seen == [("POST", SEND_PATH)]
    assert agentmail.bodies == [
        {"to": [OPERATOR], "subject": "Report", "text": "All green"}
    ]


def test_send_posts_cc_bcc_and_html_when_given(agentmail: FakeAgentMail) -> None:
    """The cc, bcc, and html the caller gives reach the body."""
    agentmail.answer("POST", SEND_PATH, (200, SENT))
    arguments = {**SEND, "cc": [TEAMMATE], "bcc": [], "html": "<p>All green</p>"}

    assert _call("message_send", arguments) == _success(**SENT)
    assert agentmail.bodies == [
        {
            "to": [OPERATOR],
            "cc": [TEAMMATE],
            "bcc": [],
            "subject": "Report",
            "text": "All green",
            "html": "<p>All green</p>",
        }
    ]


def test_send_matches_addresses_without_regard_to_case(
    agentmail: FakeAgentMail,
) -> None:
    """A mixed-case inbox and recipients match lower-case and *@domain entries."""
    path = "/inboxes/Ops@AgentMail.TO/messages/send"
    agentmail.answer("POST", path, (200, SENT))
    arguments = {
        **SEND,
        "inbox": "Ops@AgentMail.TO",
        "to": ["Operator@Example.COM", "Dev@Team.Example.Test"],
    }

    assert _call("message_send", arguments) == _success(**SENT)
    assert agentmail.seen == [("POST", path)]


def _outside(address: str) -> str:
    return f"recipient '{address}' is not in AGENTMAIL_RECIPIENTS"


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        (
            {**SEND, "inbox": "other@agentmail.to"},
            "inbox 'other@agentmail.to' is not in AGENTMAIL_INBOXES",
        ),
        (
            {**SEND, "inbox": "other@agentmail.to", "to": [STRANGER]},
            "inbox 'other@agentmail.to' is not in AGENTMAIL_INBOXES",
        ),
        ({**SEND, "to": [OPERATOR, STRANGER]}, _outside(STRANGER)),
        ({**SEND, "cc": [STRANGER]}, _outside(STRANGER)),
        ({**SEND, "bcc": [TEAMMATE, STRANGER]}, _outside(STRANGER)),
        ({**SEND, "to": [STRANGER], "cc": ["x@elsewhere.test"]}, _outside(STRANGER)),
        (
            {**SEND, "cc": ["x@elsewhere.test"], "bcc": [STRANGER]},
            _outside("x@elsewhere.test"),
        ),
        (
            {**SEND, "to": ["dev@sub.team.example.test"]},
            _outside("dev@sub.team.example.test"),
        ),
    ],
)
def test_send_refuses_an_address_outside_the_grant_before_any_request(
    agentmail: FakeAgentMail, arguments: dict[str, object], reason: str
) -> None:
    """The inbox, then to, cc, and bcc in turn, are checked; the first miss refuses."""
    assert _call("message_send", arguments) == _refusal(reason)
    assert agentmail.seen == []


@pytest.mark.parametrize("member", ["inbox", "to", "cc", "bcc"])
@pytest.mark.parametrize(
    "value", [f"Operator <{OPERATOR}>", f"{OPERATOR}, {TEAMMATE}", f"{OPERATOR}\n"]
)
def test_send_refuses_a_value_that_is_not_one_address(
    agentmail: FakeAgentMail, member: str, value: str
) -> None:
    """A display name, a list, or a trailing newline is refused before any request."""
    arguments = {**SEND, member: value if member == "inbox" else [value]}

    assert _call("message_send", arguments) == _refusal(f"'{value}' is not an address")
    assert agentmail.seen == []


@pytest.mark.parametrize(
    ("answer", "missing"),
    [
        ({"thread_id": "thd-1"}, "message_id"),
        ({"message_id": 7, "thread_id": "thd-1"}, "message_id"),
        ({"message_id": "<m-2@agentmail.to>"}, "thread_id"),
        ({"message_id": "<m-2@agentmail.to>", "thread_id": None}, "thread_id"),
    ],
)
def test_send_answered_without_an_id_fails(
    agentmail: FakeAgentMail, answer: dict[str, object], missing: str
) -> None:
    """A send answer without a string message_id or thread_id fails."""
    agentmail.answer("POST", SEND_PATH, (200, answer))

    assert _call("message_send", SEND) == _failure(
        f"POST {SEND_PATH} answered no {missing}"
    )


def test_send_is_not_sent_again_after_a_server_error(
    agentmail: FakeAgentMail,
) -> None:
    """A 503 to a send fails at once, so the message is never sent twice."""
    agentmail.answer("POST", SEND_PATH, (503, b"busy"), (200, SENT))

    assert _call("message_send", SEND) == _failure(
        f"POST {SEND_PATH} answered 503: busy"
    )
    assert agentmail.seen == [("POST", SEND_PATH)]


def test_a_send_answered_429_is_retried_until_its_45_second_deadline(
    agentmail: FakeAgentMail, clock: FakeClock
) -> None:
    """Each action runs under a deadline 45 seconds after it starts."""
    agentmail.answer("POST", SEND_PATH, (429, b"slow down"))

    assert _call("message_send", SEND) == _failure(
        f"POST {SEND_PATH} answered 429: slow down"
    )
    assert START + 30 < clock.now < START + 45


def test_reply_sends_to_the_reply_to_addresses(agentmail: FakeAgentMail) -> None:
    """A reply reads the original, then posts to its reply_to, never reply_all."""
    _serve_original(agentmail, reply_to=[f"Team <{TEAMMATE}>", "Operator@Example.com"])

    assert _call("message_reply", {**REPLY, "html": "<p>Thanks</p>"}) == _success(
        **SENT
    )
    assert agentmail.seen == [("GET", MESSAGE_PATH), ("POST", REPLY_PATH)]
    assert agentmail.bodies == [
        None,
        {
            "to": [TEAMMATE, "Operator@Example.com"],
            "text": "Thanks",
            "html": "<p>Thanks</p>",
        },
    ]


@pytest.mark.parametrize("reply_to", [{}, {"reply_to": []}, {"reply_to": None}])
def test_reply_with_no_reply_to_sends_to_the_bare_from_address(
    agentmail: FakeAgentMail, reply_to: dict[str, object]
) -> None:
    """With no reply_to, the reply goes to the from address, its name dropped."""
    agentmail.answer("GET", MESSAGE_PATH, (200, {**MESSAGE, **reply_to}))
    agentmail.answer("POST", REPLY_PATH, (200, SENT))

    assert _call("message_reply", REPLY) == _success(**SENT)
    assert agentmail.bodies == [None, {"to": [OPERATOR], "text": "Thanks"}]


@pytest.mark.parametrize(
    ("members", "reason"),
    [
        ({"from": STRANGER}, _outside(STRANGER)),
        ({"from": STRANGER, "reply_to": [OPERATOR]}, _outside(STRANGER)),
        ({"reply_to": [OPERATOR, f"Someone <{STRANGER}>"]}, _outside(STRANGER)),
        (
            {"from": f"{OPERATOR}, {STRANGER}"},
            f"the original message's from '{OPERATOR}, {STRANGER}' is not one "
            "address the plugin can check",
        ),
        (
            {"from": "Operator"},
            "the original message's from 'Operator' is not one address the plugin "
            "can check",
        ),
        (
            {"reply_to": [f"{TEAMMATE}, {OPERATOR}"]},
            f"the original message's reply_to '{TEAMMATE}, {OPERATOR}' is not one "
            "address the plugin can check",
        ),
        (
            {"reply_to": ["<operator@localhost>"]},
            "the original message's reply_to '<operator@localhost>' is not one "
            "address the plugin can check",
        ),
    ],
)
def test_reply_refuses_an_original_outside_the_grant_after_the_get(
    agentmail: FakeAgentMail, members: dict[str, object], reason: str
) -> None:
    """A from or reply_to outside the grant, or not one address, posts nothing."""
    _serve_original(agentmail, **members)

    assert _call("message_reply", REPLY) == _refusal(reason)
    assert agentmail.seen == [("GET", MESSAGE_PATH)]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        (
            {**REPLY, "inbox": "other@agentmail.to"},
            "inbox 'other@agentmail.to' is not in AGENTMAIL_INBOXES",
        ),
        ({**REPLY, "inbox": f"A <{INBOX}>"}, f"'A <{INBOX}>' is not an address"),
        ({**REPLY, "message_id": ".."}, "'..' cannot be a path segment"),
    ],
)
def test_reply_refuses_a_bad_inbox_or_id_before_any_request(
    agentmail: FakeAgentMail, arguments: dict[str, object], reason: str
) -> None:
    """An inbox outside the grant, or an id that cannot be a segment, sends nothing."""
    assert _call("message_reply", arguments) == _refusal(reason)
    assert agentmail.seen == []


@pytest.mark.parametrize(
    ("members", "reason"),
    [
        ({"from": None}, "answered no from"),
        ({"from": [OPERATOR]}, "answered no from"),
        ({"reply_to": OPERATOR}, "answered a reply_to that is not a list of strings"),
        ({"reply_to": [7]}, "answered a reply_to that is not a list of strings"),
    ],
)
def test_reply_to_an_original_with_a_malformed_sender_fails(
    agentmail: FakeAgentMail, members: dict[str, object], reason: str
) -> None:
    """A from that is not a string, or a reply_to that is not strings, fails."""
    _serve_original(agentmail, **members)

    assert _call("message_reply", REPLY) == _failure(f"GET {MESSAGE_PATH} {reason}")
    assert agentmail.seen == [("GET", MESSAGE_PATH)]


def test_reply_to_an_original_with_no_from_fails(agentmail: FakeAgentMail) -> None:
    """An original whose answer has no from member fails."""
    original = {key: value for key, value in MESSAGE.items() if key != "from"}
    agentmail.answer("GET", MESSAGE_PATH, (200, original))

    assert _call("message_reply", REPLY) == _failure(
        f"GET {MESSAGE_PATH} answered no from"
    )


def test_reply_answered_without_an_id_fails(agentmail: FakeAgentMail) -> None:
    """A reply answer without a string thread_id fails as a send's does."""
    _serve_original(agentmail)
    agentmail.answer("POST", REPLY_PATH, (200, {"message_id": "<m-2@agentmail.to>"}))

    assert _call("message_reply", REPLY) == _failure(
        f"POST {REPLY_PATH} answered no thread_id"
    )


def test_reply_whose_original_cannot_be_read_fails(agentmail: FakeAgentMail) -> None:
    """A GET of the original that fails ends the call before any post."""
    assert _call("message_reply", REPLY) == _failure(
        f'GET {MESSAGE_PATH} answered 404: {{"name": "NotFoundError"}}'
    )
    assert agentmail.seen == [("GET", MESSAGE_PATH)]


def test_thread_list_returns_the_threads_at_the_default_limit(
    agentmail: FakeAgentMail,
) -> None:
    """A list asks for 20 threads, and keeps each thread's stated members."""
    agentmail.answer(
        "GET",
        _with(THREADS_PATH, limit=20),
        (
            200,
            {
                "threads": [{**THREAD, "inbox_id": INBOX, "size": 9}],
                "count": 1,
                "next_page_token": "p-2",
            },
        ),
    )

    assert _call("thread_list", {"inbox": INBOX}) == _success(
        threads=[THREAD], next_page_token="p-2"
    )
    assert agentmail.seen == [("GET", _with(THREADS_PATH, limit=20))]


def test_thread_list_sends_the_limit_page_token_and_labels_given(
    agentmail: FakeAgentMail,
) -> None:
    """Each label is its own labels parameter; a non-string token is left out."""
    path = _with(THREADS_PATH, limit=5, page_token="p-2", labels=["unread", "inbox"])
    agentmail.answer(
        "GET",
        path,
        (200, {"threads": [{"thread_id": "thd-2"}], "next_page_token": None}),
    )
    arguments = {
        "inbox": INBOX,
        "limit": 5,
        "page_token": "p-2",
        "labels": ["unread", "inbox"],
    }

    assert _call("thread_list", arguments) == _success(threads=[{"thread_id": "thd-2"}])
    assert agentmail.seen == [("GET", path)]


@pytest.mark.parametrize(
    ("member", "value"),
    [
        ("subject", 7),
        ("preview", None),
        ("last_message_id", [MESSAGE_ID]),
        ("timestamp", 1765274400),
        ("senders", OPERATOR),
        ("recipients", [INBOX, 7]),
        ("labels", {"received": True}),
        ("message_count", True),
        ("message_count", "2"),
        ("message_count", 2.5),
    ],
)
def test_thread_list_drops_a_mistyped_member(
    agentmail: FakeAgentMail, member: str, value: object
) -> None:
    """A thread member whose value is not of its stated type is left out."""
    agentmail.answer(
        "GET",
        _with(THREADS_PATH, limit=20),
        (200, {"threads": [{**THREAD, member: value}]}),
    )
    expected = {key: value for key, value in THREAD.items() if key != member}

    assert _call("thread_list", {"inbox": INBOX}) == _success(threads=[expected])


def test_thread_list_skips_an_entry_with_no_thread_id(
    agentmail: FakeAgentMail,
) -> None:
    """An entry that is not an object or has no string thread_id is skipped."""
    agentmail.answer(
        "GET",
        _with(THREADS_PATH, limit=20),
        (200, {"threads": ["thd-0", {"subject": "x"}, {"thread_id": 3}, THREAD]}),
    )

    assert _call("thread_list", {"inbox": INBOX}) == _success(threads=[THREAD])


@pytest.mark.parametrize("answer", [{}, {"threads": "thd-1"}])
def test_thread_list_of_an_answer_with_no_threads_list_fails(
    agentmail: FakeAgentMail, answer: dict[str, object]
) -> None:
    """An answer without a threads list fails the call."""
    agentmail.answer("GET", _with(THREADS_PATH, limit=20), (200, answer))

    assert _call("thread_list", {"inbox": INBOX}) == _failure(
        f"GET {THREADS_PATH} answered threads that are not a list"
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("thread_list", {"inbox": "other@agentmail.to"}),
        ("thread_get", {"inbox": "other@agentmail.to", "thread_id": "thd-1"}),
    ],
)
def test_a_read_refuses_an_inbox_outside_the_grant_before_any_request(
    agentmail: FakeAgentMail, name: str, arguments: dict[str, object]
) -> None:
    """Reading an inbox the grant does not name sends nothing."""
    assert _call(name, arguments) == _refusal(
        "inbox 'other@agentmail.to' is not in AGENTMAIL_INBOXES"
    )
    assert agentmail.seen == []


@pytest.mark.parametrize("thread_id", [".", ".."])
def test_thread_get_refuses_an_id_that_cannot_be_a_segment_before_any_request(
    agentmail: FakeAgentMail, thread_id: str
) -> None:
    """A thread id of a dot segment is refused, and nothing is sent."""
    assert _call("thread_get", {"inbox": INBOX, "thread_id": thread_id}) == _refusal(
        f"'{thread_id}' cannot be a path segment"
    )
    assert agentmail.seen == []


def test_thread_get_returns_the_thread_and_its_messages(
    agentmail: FakeAgentMail,
) -> None:
    """A read asks for 10 messages, and keeps each message's stated members."""
    agentmail.answer(
        "GET",
        _with(THREAD_PATH, limit=10),
        (
            200,
            {
                **THREAD,
                "messages": [{**MESSAGE, "html": "<p>x</p>", "thread_id": "thd-1"}],
                "next_page_token": "p-2",
            },
        ),
    )

    assert _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}) == _success(
        thread_id="thd-1", subject="Report", messages=[MESSAGE], next_page_token="p-2"
    )
    assert agentmail.seen == [("GET", _with(THREAD_PATH, limit=10))]


def test_thread_get_encodes_the_thread_id_and_sends_the_limit_and_page_token(
    agentmail: FakeAgentMail,
) -> None:
    """The caller's id is one path segment, and is the id the result names."""
    path = _with(f"{THREADS_PATH}/thd%201%2Fx", limit=3, page_token="p-2")
    agentmail.answer(
        "GET",
        path,
        (200, {"thread_id": "other", "subject": 7, "messages": []}),
    )
    arguments = {
        "inbox": INBOX,
        "thread_id": "thd 1/x",
        "limit": 3,
        "page_token": "p-2",
    }

    assert _call("thread_get", arguments) == _success(thread_id="thd 1/x", messages=[])
    assert agentmail.seen == [("GET", path)]


@pytest.mark.parametrize(
    ("member", "value"),
    [
        ("from", 7),
        ("subject", None),
        ("timestamp", 1765274400),
        ("text", ["All green"]),
        ("extracted_text", {"text": "x"}),
        ("to", INBOX),
        ("cc", [None]),
        ("labels", "received"),
    ],
)
def test_thread_get_drops_a_mistyped_member(
    agentmail: FakeAgentMail, member: str, value: object
) -> None:
    """A message member whose value is not of its stated type is left out."""
    agentmail.answer(
        "GET",
        _with(THREAD_PATH, limit=10),
        (200, {"messages": [{**MESSAGE, member: value}]}),
    )
    expected = {key: value for key, value in MESSAGE.items() if key != member}

    assert _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}) == _success(
        thread_id="thd-1", messages=[expected]
    )


def test_thread_get_skips_a_message_with_no_message_id(
    agentmail: FakeAgentMail,
) -> None:
    """An entry that is not an object or has no string message_id is skipped."""
    agentmail.answer(
        "GET",
        _with(THREAD_PATH, limit=10),
        (200, {"messages": [None, {"text": "x"}, {"message_id": 1}, MESSAGE]}),
    )

    assert _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}) == _success(
        thread_id="thd-1", messages=[MESSAGE]
    )


@pytest.mark.parametrize(
    ("text", "extracted_text", "truncated"),
    [
        ("t" * 8001, "e" * 8000, True),
        ("t" * 8000, "e" * 8001, True),
        ("t" * 8000, "e" * 8000, False),
    ],
)
def test_thread_get_cuts_long_text_and_marks_it_truncated(
    agentmail: FakeAgentMail, text: str, extracted_text: str, truncated: bool
) -> None:
    """Text over 8,000 characters is cut to 8,000, and the message says so."""
    agentmail.answer(
        "GET",
        _with(THREAD_PATH, limit=10),
        (
            200,
            {
                "messages": [
                    {
                        "message_id": MESSAGE_ID,
                        "text": text,
                        "extracted_text": extracted_text,
                    }
                ]
            },
        ),
    )

    result = _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"})

    assert result["messages"] == [
        {
            "message_id": MESSAGE_ID,
            "text": text[:8000],
            "extracted_text": extracted_text[:8000],
            **({"truncated": True} if truncated else {}),
        }
    ]


@pytest.mark.parametrize("answer", [{}, {"messages": {"message_id": MESSAGE_ID}}])
def test_thread_get_of_an_answer_with_no_messages_list_fails(
    agentmail: FakeAgentMail, answer: dict[str, object]
) -> None:
    """An answer without a messages list fails the call."""
    agentmail.answer("GET", _with(THREAD_PATH, limit=10), (200, answer))

    assert _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}) == _failure(
        f"GET {THREAD_PATH} answered messages that are not a list"
    )


def test_a_result_over_the_output_budget_fails(agentmail: FakeAgentMail) -> None:
    """A result whose compact encoding passes 200,000 bytes asks for a smaller limit."""
    message = {
        "message_id": MESSAGE_ID,
        "text": "t" * 8000,
        "extracted_text": "e" * 8000,
    }
    agentmail.answer(
        "GET", _with(THREAD_PATH, limit=20), (200, {"messages": [message] * 13})
    )
    whole = _success(thread_id="thd-1", messages=[message] * 13)
    size = len(json.dumps(whole, separators=(",", ":")).encode())

    result = _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1", "limit": 20})

    assert result == _failure(
        f"the result is {size} bytes, over the plugin's budget of 200000; "
        "ask for a smaller limit"
    )


def test_a_result_at_the_output_budget_succeeds(
    agentmail: FakeAgentMail, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result whose encoding is exactly the budget is returned."""
    agentmail.answer("GET", _with(THREAD_PATH, limit=10), (200, {"messages": []}))
    expected = _success(thread_id="thd-1", messages=[])
    size = len(json.dumps(expected, separators=(",", ":")).encode())
    monkeypatch.setattr(actions, "OUTPUT_BUDGET_BYTES", size)

    assert _call("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}) == expected

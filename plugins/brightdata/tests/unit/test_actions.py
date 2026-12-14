import json
from collections.abc import Mapping
from pathlib import Path

import pytest
from agent_proxy.plugins import ScriptAction, parse_manifest, schema_validator
from brightdata_plugin import actions, api
from brightdata_plugin.errors import ApiError, RefusalError

TOKEN = "unit-brightdata-key"
SERP_ZONE = "unit_serp"
UNLOCKER_ZONE = "unit_unlocker"
START = 1000.0
MANIFEST_PATH = Path(__file__).parents[2] / "manifest.json"
OUTPUT_SCHEMAS = {
    name: action.output_schema
    for name, action in parse_manifest(MANIFEST_PATH.read_bytes()).actions.items()
    if isinstance(action, ScriptAction)
}
PAGE = "https://example.com/docs?a=1"
NOT_AN_OBJECT = "POST /request answered a body that is not a JSON object"
SEARCH_BASE = "https://www.google.com/search?"


class FakeRequest:
    """A stand-in for api.request that answers from one answer and records its calls."""

    def __init__(self) -> None:
        """Start with an empty 200 answer, no calls, and no failure."""
        self.answer = api.Answer(status=200, body=b"{}", cut=False)
        self.calls: list[tuple[Mapping[str, object], float]] = []
        self.failure: Exception | None = None

    def serve(self, body: object, *, status: int = 200, cut: bool = False) -> None:
        """Answer with body, as JSON unless it is bytes."""
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answer = api.Answer(status=status, body=raw, cut=cut)

    def __call__(self, body: Mapping[str, object], *, deadline: float) -> api.Answer:
        """Record the call, then raise the failure or return the answer."""
        self.calls.append((body, deadline))
        if self.failure is not None:
            raise self.failure
        return self.answer


@pytest.fixture
def bright(monkeypatch: pytest.MonkeyPatch) -> FakeRequest:
    """Put a FakeRequest in place of api.request, and set the grant's env."""
    fake = FakeRequest()
    monkeypatch.setattr(api, "request", fake)
    monkeypatch.setattr(api, "clock", lambda: START)
    monkeypatch.setenv("BRIGHTDATA_API_KEY", TOKEN)
    monkeypatch.setenv("BRIGHTDATA_SERP_ZONE", SERP_ZONE)
    monkeypatch.setenv("BRIGHTDATA_UNLOCKER_ZONE", UNLOCKER_ZONE)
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
        "stderr": f"brightdata plugin refused: {stderr}\n",
    }


def _entry(position: int) -> dict[str, object]:
    return {
        "title": f"Title {position}",
        "link": f"https://example.com/{position}",
        "description": f"Snippet {position}",
        "rank": position,
    }


def _result(position: int) -> dict[str, object]:
    return {
        "title": f"Title {position}",
        "url": f"https://example.com/{position}",
        "snippet": f"Snippet {position}",
    }


def test_the_actions_are_the_two() -> None:
    """ACTIONS names exactly the two Bright Data actions."""
    assert set(actions.ACTIONS) == {"web_search", "web_fetch"}


def test_web_search_sends_the_google_url_to_the_serp_zone(bright: FakeRequest) -> None:
    """The body names the SERP zone, the parsed-JSON Google URL, and raw format."""
    bright.serve({"organic": []})

    result = _call("web_search", {"query": "agent proxy"})

    assert result == _success(results=[])
    assert bright.calls == [
        (
            {
                "zone": SERP_ZONE,
                "url": f"{SEARCH_BASE}q=agent+proxy&brd_json=1",
                "format": "raw",
            },
            START + 50,
        )
    ]


def test_web_search_adds_the_lower_cased_country(bright: FakeRequest) -> None:
    """A country becomes gl, lower-cased, after brd_json."""
    bright.serve({"organic": []})

    _call("web_search", {"query": "agent proxy", "country": "CA"})

    assert bright.calls[0][0]["url"] == f"{SEARCH_BASE}q=agent+proxy&brd_json=1&gl=ca"


def test_web_search_encodes_the_query(bright: FakeRequest) -> None:
    """Reserved and non-ASCII characters of the query are percent-encoded."""
    bright.serve({"organic": []})

    _call("web_search", {"query": "a b&c=d é#"})

    assert bright.calls[0][0]["url"] == (
        f"{SEARCH_BASE}q=a+b%26c%3Dd+%C3%A9%23&brd_json=1"
    )


def test_web_search_maps_each_organic_entry(bright: FakeRequest) -> None:
    """title, link, and description become title, url, and snippet."""
    bright.serve({"organic": [_entry(1), _entry(2)], "related": [1]})

    assert _call("web_search", {"query": "q"}) == _success(
        results=[_result(1), _result(2)]
    )


def test_web_search_drops_the_entries_it_cannot_map(bright: FakeRequest) -> None:
    """An entry that is no object, or lacks a string link or title, is dropped."""
    bright.serve(
        {
            "organic": [
                "text",
                None,
                {"title": "No link"},
                {"link": "https://example.com/no-title"},
                {"title": 5, "link": "https://example.com/n"},
                {"title": "Bad link", "link": ["x"]},
                _entry(1),
            ]
        }
    )

    assert _call("web_search", {"query": "q"}) == _success(results=[_result(1)])


def test_web_search_leaves_out_a_snippet_that_is_not_a_string(
    bright: FakeRequest,
) -> None:
    """An entry whose description is absent or not a string has no snippet."""
    bright.serve(
        {
            "organic": [
                {"title": "A", "link": "https://example.com/a"},
                {"title": "B", "link": "https://example.com/b", "description": None},
            ]
        }
    )

    assert _call("web_search", {"query": "q"}) == _success(
        results=[
            {"title": "A", "url": "https://example.com/a"},
            {"title": "B", "url": "https://example.com/b"},
        ]
    )


def test_web_search_keeps_the_first_count_results_after_the_drops(
    bright: FakeRequest,
) -> None:
    """The count cuts the mapped entries, so a dropped entry does not use a place."""
    bright.serve({"organic": [{"title": "bad"}, _entry(1), _entry(2), _entry(3)]})

    result = _call("web_search", {"query": "q", "count": 2})

    assert result == _success(results=[_result(1), _result(2)])


def test_web_search_returns_ten_results_by_default(bright: FakeRequest) -> None:
    """With no count, the first ten of twelve entries return."""
    bright.serve({"organic": [_entry(position) for position in range(12)]})

    result = _call("web_search", {"query": "q"})

    assert result == _success(results=[_result(position) for position in range(10)])


def test_web_search_takes_a_float_count_with_no_fraction(bright: FakeRequest) -> None:
    """The schema's integer accepts 2.0, so the action reads it as 2."""
    bright.serve({"organic": [_entry(1), _entry(2), _entry(3)]})

    result = _call("web_search", {"query": "q", "count": 2.0})

    assert result == _success(results=[_result(1), _result(2)])


@pytest.mark.parametrize("body", [{}, {"organic": None}, {"organic": []}])
def test_web_search_answers_no_results_without_organic_entries(
    bright: FakeRequest, body: dict[str, object]
) -> None:
    """An absent, null, or empty organic is zero results."""
    bright.serve(body)

    assert _call("web_search", {"query": "q"}) == _success(results=[])


@pytest.mark.parametrize("organic", ["text", {"title": "x"}, 5, True])
def test_web_search_fails_organic_results_that_are_not_a_list(
    bright: FakeRequest, organic: object
) -> None:
    """An organic that is present and not a list is a failure."""
    bright.serve({"organic": organic})

    assert _call("web_search", {"query": "q"}) == _failure(
        "POST /request answered organic results that are not a list"
    )


@pytest.mark.parametrize("status", [404, 500, 302, 199, 301])
def test_web_search_fails_a_google_status_outside_2xx(
    bright: FakeRequest, status: int
) -> None:
    """A status outside 2xx names the status and quotes nothing of the body."""
    bright.serve(b"secret page text", status=status)

    assert _call("web_search", {"query": "q"}) == _failure(
        f"Google answered {status} through Bright Data"
    )


@pytest.mark.parametrize(
    "body",
    [b"[]", b'"text"', b"5", b"null", b"not json", b"\xff\xfe", b"", b"[" * 200_000],
)
def test_web_search_fails_a_body_that_is_not_a_json_object(
    bright: FakeRequest, body: bytes
) -> None:
    """An array, a scalar, bad JSON, bad UTF-8, or too deep a body fails, unquoted."""
    bright.serve(body)

    assert _call("web_search", {"query": "q"}) == _failure(NOT_AN_OBJECT)


def test_web_search_fails_a_cut_body(bright: FakeRequest) -> None:
    """A body cut at the read limit fails, even when it parses."""
    bright.serve({"organic": [_entry(1)]}, cut=True)

    assert _call("web_search", {"query": "q"}) == _failure(NOT_AN_OBJECT)


@pytest.mark.parametrize("country", ["us\n", "usa", "u", "u1", "é1", "", " us"])
def test_web_search_refuses_a_country_that_is_not_two_letters(
    bright: FakeRequest, country: str
) -> None:
    """A country that does not fully match two ASCII letters is refused."""
    result = actions.run_script(
        "web_search", json.dumps({"query": "q", "country": country}).encode()
    )

    assert result == _refusal(f"'{country}' is not a two-letter country code")
    assert bright.calls == []


def test_web_search_ignores_the_unlocker_zone(
    bright: FakeRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant that sets only the SERP zone runs web_search."""
    monkeypatch.delenv("BRIGHTDATA_UNLOCKER_ZONE")
    bright.serve({"organic": []})

    assert _call("web_search", {"query": "q"}) == _success(results=[])


def test_web_fetch_ignores_the_serp_zone(
    bright: FakeRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant that sets only the Unlocker zone runs web_fetch."""
    monkeypatch.delenv("BRIGHTDATA_SERP_ZONE")
    bright.serve(b"# Page")

    assert _call("web_fetch", {"url": PAGE})["exit_code"] == 0


def test_web_search_refuses_an_unset_zone_before_any_request(
    bright: FakeRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no SERP zone the action is refused and sends nothing."""
    monkeypatch.delenv("BRIGHTDATA_SERP_ZONE")

    assert _call("web_search", {"query": "q"}) == _refusal(
        "BRIGHTDATA_SERP_ZONE is not set; the grant's env sets it"
    )
    assert bright.calls == []


def test_web_fetch_sends_the_unlocker_body(bright: FakeRequest) -> None:
    """The body names the Unlocker zone, the URL, raw format, and markdown."""
    bright.serve(b"# Page")

    result = _call("web_fetch", {"url": PAGE})

    assert result == _success(url=PAGE, status_code=200, markdown="# Page")
    assert bright.calls == [
        (
            {
                "zone": UNLOCKER_ZONE,
                "url": PAGE,
                "format": "raw",
                "data_format": "markdown",
            },
            START + 170,
        )
    ]


def test_web_fetch_asks_for_a_render_with_the_string_true(bright: FakeRequest) -> None:
    """A true render adds "render": "true"; a false one adds nothing."""
    bright.serve(b"# Page")

    _call("web_fetch", {"url": PAGE, "render": True})
    _call("web_fetch", {"url": PAGE, "render": False})

    unrendered = {
        "zone": UNLOCKER_ZONE,
        "url": PAGE,
        "format": "raw",
        "data_format": "markdown",
    }
    assert [body for body, _deadline in bright.calls] == [
        {**unrendered, "render": "true"},
        unrendered,
    ]


@pytest.mark.parametrize("status", [200, 404, 500])
def test_web_fetch_returns_the_targets_status_as_a_success(
    bright: FakeRequest, status: int
) -> None:
    """A target's non-2xx status is in status_code, and the call succeeds."""
    bright.serve(b"Not found", status=status)

    assert _call("web_fetch", {"url": PAGE}) == _success(
        url=PAGE, status_code=status, markdown="Not found"
    )


def test_web_fetch_replaces_each_bad_byte(bright: FakeRequest) -> None:
    """The markdown is the body in UTF-8, with a replacement for each bad byte."""
    bright.serve("café ".encode() + b"\xff\xfe!")

    result = _call("web_fetch", {"url": PAGE})

    assert result["markdown"] == "café ��!"


def test_web_fetch_marks_a_page_cut_at_the_read_limit(bright: FakeRequest) -> None:
    """A cut body returns with markdown_truncated true."""
    bright.serve(b"# Start", cut=True)

    assert _call("web_fetch", {"url": PAGE}) == _success(
        url=PAGE, status_code=200, markdown="# Start", markdown_truncated=True
    )


@pytest.mark.parametrize(
    ("max_chars", "markdown", "truncated"),
    [
        (10_485_760, "abcd", False),
        (5, "abcd", False),
        (4, "abcd", False),
        (3, "abc", True),
        (1, "a", True),
    ],
)
def test_web_fetch_cuts_the_markdown_to_max_chars(
    bright: FakeRequest, max_chars: int, markdown: str, truncated: bool
) -> None:
    """The markdown is cut when longer than max_chars, and left alone when not."""
    bright.serve(b"abcd")

    result = _call("web_fetch", {"url": PAGE, "max_chars": max_chars})

    assert result == _success(
        url=PAGE,
        status_code=200,
        markdown=markdown,
        **({"markdown_truncated": True} if truncated else {}),
    )


def test_web_fetch_counts_characters_not_bytes(bright: FakeRequest) -> None:
    """max_chars cuts at characters, so a multi-byte character stays whole."""
    bright.serve("é€\U0001f600z".encode())

    result = _call("web_fetch", {"url": PAGE, "max_chars": 3})

    assert result["markdown"] == "é€\U0001f600"
    assert result["markdown_truncated"] is True


def test_web_fetch_takes_a_float_max_chars_with_no_fraction(
    bright: FakeRequest,
) -> None:
    """The schema's integer accepts 2.0, so the action reads it as 2."""
    bright.serve(b"abcd")

    result = _call("web_fetch", {"url": PAGE, "max_chars": 2.0})

    assert result["markdown"] == "ab"


def test_web_fetch_marks_a_page_cut_at_the_read_limit_and_by_max_chars(
    bright: FakeRequest,
) -> None:
    """A cut body that max_chars does not cut is still marked."""
    bright.serve(b"abcd", cut=True)

    result = _call("web_fetch", {"url": PAGE, "max_chars": 100})

    assert result["markdown_truncated"] is True


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/\n",
        "ftp://example.com/",
        "example.com",
        "https://",
        "https://exa mple.com/",
        " https://example.com/",
        "https://example.com/ x",
    ],
)
def test_web_fetch_refuses_a_url_that_is_not_http_or_https(
    bright: FakeRequest, url: str
) -> None:
    """A url that does not fully match http(s)://<no whitespace> is refused."""
    result = actions.run_script("web_fetch", json.dumps({"url": url}).encode())

    assert result == _refusal(f"'{url}' is not an http or https URL")
    assert bright.calls == []


def test_web_fetch_refuses_an_unset_zone_before_any_request(
    bright: FakeRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no Unlocker zone the action is refused and sends nothing."""
    monkeypatch.delenv("BRIGHTDATA_UNLOCKER_ZONE")

    assert _call("web_fetch", {"url": PAGE}) == _refusal(
        "BRIGHTDATA_UNLOCKER_ZONE is not set; the grant's env sets it"
    )
    assert bright.calls == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [("web_search", {"query": "q"}), ("web_fetch", {"url": PAGE})],
)
def test_an_api_failure_is_exit_1_with_its_reason(
    bright: FakeRequest, name: str, arguments: dict[str, object]
) -> None:
    """An ApiError from the HTTP layer is exit 1 with its reason on stderr."""
    bright.failure = ApiError("POST /request answered 502 from Bright Data: x", 502)

    assert _call(name, arguments) == _failure(
        "POST /request answered 502 from Bright Data: x"
    )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [("web_search", {"query": "q"}), ("web_fetch", {"url": PAGE})],
)
def test_a_refusal_from_the_http_layer_is_exit_2(
    bright: FakeRequest, name: str, arguments: dict[str, object]
) -> None:
    """A RefusalError from the HTTP layer is exit 2 with the refusal prefix."""
    bright.failure = RefusalError("BRIGHTDATA_API_KEY is not set")

    assert _call(name, arguments) == _refusal("BRIGHTDATA_API_KEY is not set")

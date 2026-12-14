import json
from pathlib import Path

import pytest
from harness import (
    BRIGHTDATA_API_KEY,
    GRANT_ENV,
    SERP_ZONE,
    UNLOCKER_ZONE,
    FakeApiLog,
    RunAction,
)

API_HOST = "ub.api.brightdata.com"
PAGE_URL = "https://example.test/page"
MISSING_PAGE = "# Not found\n\nThe page does not exist.\n"
LARGE_PAGE = "0123456789abcde\n" * 18750
LARGE_PAGE_CHARACTERS = 300_000
CAP_BYTES = 256 * 1024
UNKNOWN_ZONE = "unknown_zone"


def succeeded(**data: object) -> dict[str, object]:
    """Return a successful result holding data."""
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def failed(reason: str) -> dict[str, object]:
    """Return the result of a failed request for reason."""
    return {"exit_code": 1, "stdout": "", "stderr": f"{reason}\n"}


def refused(reason: str) -> dict[str, object]:
    """Return the result of a refusal for reason."""
    return {
        "exit_code": 2,
        "stdout": "",
        "stderr": f"brightdata plugin refused: {reason}\n",
    }


def fetched_page(url: str, *, rendered: bool) -> str:
    """Return the markdown the fake answers for url, with or without render."""
    return f"# Fetched page\n\nurl: {url}\nrender: {str(rendered).lower()}\n"


def unlocker_body(url: str, **changes: object) -> dict[str, object]:
    """Return the body of a fetch of url through the granted zone, with changes."""
    return {
        "zone": UNLOCKER_ZONE,
        "url": url,
        "format": "raw",
        "data_format": "markdown",
        **changes,
    }


@pytest.mark.parametrize(
    ("arguments", "google_url"),
    [
        pytest.param(
            {"query": "example domain"},
            "https://www.google.com/search?q=example+domain&brd_json=1",
            id="no country",
        ),
        pytest.param(
            {"query": "example domain", "country": "US"},
            "https://www.google.com/search?q=example+domain&brd_json=1&gl=us",
            id="a country",
        ),
    ],
)
def test_web_search_returns_the_well_formed_organic_results(
    run_action: RunAction,
    fake_api_log: FakeApiLog,
    arguments: dict[str, object],
    google_url: str,
) -> None:
    """The fake's two entries with a link come back; the one with none is dropped."""
    outcome = run_action("web_search", arguments)

    assert outcome.content == succeeded(
        results=[
            {
                "title": "Example Domain",
                "url": "https://example.com/",
                "snippet": "This domain is for use in documentation examples.",
            },
            {
                "title": "Example - Wikipedia",
                "url": "https://en.wikipedia.org/wiki/Example",
                "snippet": "An example is a representative of a group.",
            },
        ]
    )
    (request,) = fake_api_log()
    assert (request["method"], request["path"]) == ("POST", "/request")
    assert request["body"] == {"zone": SERP_ZONE, "url": google_url, "format": "raw"}


def test_web_fetch_returns_the_page_as_markdown_with_its_status(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A fetch asks the Unlocker zone for markdown, and returns it with status 200."""
    outcome = run_action("web_fetch", {"url": PAGE_URL})

    assert outcome.content == succeeded(
        url=PAGE_URL,
        status_code=200,
        markdown=fetched_page(PAGE_URL, rendered=False),
    )
    (request,) = fake_api_log()
    assert (request["method"], request["path"]) == ("POST", "/request")
    assert request["body"] == unlocker_body(PAGE_URL)


def test_web_fetch_with_render_asks_bright_data_to_render(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A fetch with render sends render as the string true, and the fake saw it."""
    outcome = run_action("web_fetch", {"url": PAGE_URL, "render": True})

    assert outcome.content == succeeded(
        url=PAGE_URL,
        status_code=200,
        markdown=fetched_page(PAGE_URL, rendered=True),
    )
    (request,) = fake_api_log()
    assert request["body"] == unlocker_body(PAGE_URL, render="true")


def test_web_fetch_of_a_missing_page_succeeds_with_its_404(
    run_action: RunAction,
) -> None:
    """The target's own 404, in x-brd-status-code, is a result and no failure."""
    url = "https://example.test/missing"

    outcome = run_action("web_fetch", {"url": url})

    assert outcome.content == succeeded(url=url, status_code=404, markdown=MISSING_PAGE)


def test_web_fetch_of_a_large_page_overflows_to_a_file_holding_the_whole_result(
    run_action: RunAction, overflow_dir: Path
) -> None:
    """A result past the core's stdout cap goes whole to the overflow directory."""
    url = "https://example.test/large"

    outcome = run_action("web_fetch", {"url": url})

    stdout_file = Path(str(outcome.content["stdout_file"]))
    assert outcome.content == {
        "exit_code": 0,
        "stdout_file": str(stdout_file),
        "stdout_bytes": stdout_file.stat().st_size,
        "stderr": "",
        "truncated": True,
    }
    assert stdout_file.parent == overflow_dir
    assert stdout_file.stat().st_size > CAP_BYTES
    result = json.loads(stdout_file.read_bytes())
    assert len(result["markdown"]) == LARGE_PAGE_CHARACTERS
    assert result == succeeded(url=url, status_code=200, markdown=LARGE_PAGE)


def test_web_fetch_of_a_large_page_with_max_chars_returns_inline(
    run_action: RunAction, overflow_dir: Path
) -> None:
    """max_chars keeps the first characters and marks the cut, under the cap."""
    url = "https://example.test/large"

    outcome = run_action("web_fetch", {"url": url, "max_chars": 1000})

    assert outcome.content == succeeded(
        url=url,
        status_code=200,
        markdown=LARGE_PAGE[:1000],
        markdown_truncated=True,
    )
    assert list(overflow_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "arguments", "env"),
    [
        pytest.param(
            "web_search",
            {"query": "example domain"},
            {**GRANT_ENV, "BRIGHTDATA_SERP_ZONE": UNKNOWN_ZONE},
            id="web_search",
        ),
        pytest.param(
            "web_fetch",
            {"url": PAGE_URL},
            {**GRANT_ENV, "BRIGHTDATA_UNLOCKER_ZONE": UNKNOWN_ZONE},
            id="web_fetch",
        ),
    ],
)
def test_a_zone_bright_data_does_not_know_fails_with_its_error(
    run_action: RunAction,
    fake_api_log: FakeApiLog,
    name: str,
    arguments: dict[str, object],
    env: dict[str, str],
) -> None:
    """Bright Data's x-brd-error and its code reach the reason, sent once."""
    outcome = run_action(name, arguments, env=env)

    assert outcome.content == failed(
        "POST /request answered 403 from Bright Data: zone not found (zone_not_found)"
    )
    (request,) = fake_api_log()
    assert request["body"]["zone"] == UNKNOWN_ZONE
    assert request["answer"] == 403


@pytest.mark.parametrize(
    ("name", "arguments", "setting"),
    [
        pytest.param(
            "web_search",
            {"query": "example domain"},
            "BRIGHTDATA_SERP_ZONE",
            id="web_search",
        ),
        pytest.param(
            "web_fetch", {"url": PAGE_URL}, "BRIGHTDATA_UNLOCKER_ZONE", id="web_fetch"
        ),
    ],
)
def test_a_grant_with_no_zone_is_refused_before_any_request(
    run_action: RunAction,
    fake_api_log: FakeApiLog,
    name: str,
    arguments: dict[str, object],
    setting: str,
) -> None:
    """Each action reads its own zone; with none set, the fake sees nothing."""
    other_settings = {key: value for key, value in GRANT_ENV.items() if key != setting}

    outcome = run_action(name, arguments, env=other_settings)

    assert outcome.content == refused(f"{setting} is not set; the grant's env sets it")
    assert fake_api_log() == []


def test_a_key_bright_data_refuses_fails_with_its_error(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A wrong key's 401 and its x-brd-error reach the reason."""
    outcome = run_action("web_fetch", {"url": PAGE_URL}, key="wrong-key")

    assert outcome.content == failed(
        "POST /request answered 401 from Bright Data: invalid api key"
    )
    (request,) = fake_api_log()
    assert (request["authorization"], request["answer"]) == ("Bearer wrong-key", 401)


def test_web_fetch_of_a_body_that_ends_short_of_its_length_fails(
    run_action: RunAction,
) -> None:
    """An answer that closes before its declared Content-Length is a failed request."""
    outcome = run_action("web_fetch", {"url": "https://example.test/short"})

    assert outcome.content == failed(
        "POST /request failed: IncompleteRead(100 bytes read, 900 more expected)"
    )


def test_every_request_goes_to_the_api_host_with_the_key(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """Each request of a search and a fetch reaches the API host, carrying the key."""
    run_action("web_search", {"query": "example domain"})
    run_action("web_fetch", {"url": PAGE_URL, "render": True})
    log = fake_api_log()

    assert len(log) == 2
    assert {(request["host"], request["authorization"]) for request in log} == {
        (API_HOST, f"Bearer {BRIGHTDATA_API_KEY}")
    }

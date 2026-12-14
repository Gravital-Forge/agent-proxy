"""The two script actions, and run_script, which turns their errors into results.

The core validates each input against the manifest's schema before a cage
starts, so the actions do not check lengths or ranges. They close the two gaps
in that check: an integer may arrive as a float with no fraction, and a
pattern may match before a trailing newline.
"""

import json
import os
import re
from collections.abc import Callable, Mapping
from typing import NotRequired, TypedDict
from urllib.parse import urlencode

from brightdata_plugin import api, settings
from brightdata_plugin.errors import ApiError, RefusalError

REFUSAL_EXIT = 2
FAILURE_EXIT = 1
REFUSAL_PREFIX = "brightdata plugin refused: "
SEARCH_DEADLINE_SECONDS = 50
FETCH_DEADLINE_SECONDS = 170
SEARCH_URL = "https://www.google.com/search"
DEFAULT_COUNT = 10
COUNTRY = re.compile(r"[A-Za-z]{2}")
FETCHED_URL = re.compile(r"https?://[^\s]+")
NOT_AN_OBJECT = f"{api.LABEL} answered a body that is not a JSON object"
NOT_A_LIST = f"{api.LABEL} answered organic results that are not a list"


class SearchInput(TypedDict):
    query: str
    count: NotRequired[int | float]
    country: NotRequired[str]


class FetchInput(TypedDict):
    url: str
    render: NotRequired[bool]
    max_chars: NotRequired[int | float]


def web_search(arguments: SearchInput, environ: Mapping[str, str]) -> dict[str, object]:
    """Return the first count organic Google results for the query.

    Raises:
        RefusalError: the country is not two letters, the grant sets no SERP
            zone or an invalid one, or the key is unusable.
        ApiError: the request failed, Google answered outside 2xx, or the body
            is not the parsed-JSON object with a list of organic results.
    """
    country = arguments.get("country")
    if country is not None and not COUNTRY.fullmatch(country):
        raise RefusalError(f"'{country}' is not a two-letter country code")
    zone = settings.serp_zone(environ)
    query: dict[str, str | int] = {"q": arguments["query"], "brd_json": 1}
    if country is not None:
        query["gl"] = country.lower()
    body = {"zone": zone, "url": f"{SEARCH_URL}?{urlencode(query)}", "format": "raw"}
    answer = api.request(body, deadline=_deadline(SEARCH_DEADLINE_SECONDS))
    if not 200 <= answer.status < 300:
        raise ApiError(f"Google answered {answer.status} through Bright Data")
    organic = _parsed_object(answer).get("organic")
    if organic is None:
        organic = []
    if not isinstance(organic, list):
        raise ApiError(NOT_A_LIST)
    results = [result for entry in organic if (result := _mapped(entry)) is not None]
    return {"results": results[: int(arguments.get("count", DEFAULT_COUNT))]}


def _parsed_object(answer: api.Answer) -> Mapping[str, object]:
    """Return the JSON object the answer's body holds, quoting nothing of it.

    Raises:
        ApiError: the body was cut, or is not one JSON object.
    """
    if answer.cut:
        raise ApiError(NOT_AN_OBJECT)
    try:
        parsed = json.loads(answer.body)
    except (ValueError, RecursionError) as error:
        raise ApiError(NOT_AN_OBJECT) from error
    if not isinstance(parsed, dict):
        raise ApiError(NOT_AN_OBJECT)
    return parsed


def _mapped(entry: object) -> dict[str, str] | None:
    """Return the title, url, and snippet of an organic entry, or None if malformed.

    An entry is kept when it is an object whose link and title are strings. Its
    snippet is the description, when that is a string.
    """
    if not isinstance(entry, dict):
        return None
    title = entry.get("title")
    link = entry.get("link")
    if not (isinstance(title, str) and isinstance(link, str)):
        return None
    result = {"title": title, "url": link}
    description = entry.get("description")
    if isinstance(description, str):
        result["snippet"] = description
    return result


def web_fetch(arguments: FetchInput, environ: Mapping[str, str]) -> dict[str, object]:
    """Return a page as markdown with the status the page answered.

    The markdown is cut to max_chars characters when that is given and the page
    is longer. It is marked when it was cut there, or when the HTTP layer cut
    the page at its read limit.

    Raises:
        RefusalError: the url is not an http or https URL, the grant sets no
            Unlocker zone or an invalid one, or the key is unusable.
        ApiError: the request failed.
    """
    url = arguments["url"]
    if not FETCHED_URL.fullmatch(url):
        raise RefusalError(f"'{url}' is not an http or https URL")
    body: dict[str, object] = {
        "zone": settings.unlocker_zone(environ),
        "url": url,
        "format": "raw",
        "data_format": "markdown",
    }
    if arguments.get("render"):
        body["render"] = "true"
    answer = api.request(body, deadline=_deadline(FETCH_DEADLINE_SECONDS))
    markdown = answer.body.decode("utf-8", errors="replace")
    cut = answer.cut
    if "max_chars" in arguments:
        limit = int(arguments["max_chars"])
        if len(markdown) > limit:
            markdown = markdown[:limit]
            cut = True
    result: dict[str, object] = {
        "url": url,
        "status_code": answer.status,
        "markdown": markdown,
    }
    if cut:
        result["markdown_truncated"] = True
    return result


def _deadline(seconds: float) -> float:
    """Return the deadline of an action that starts now and may run seconds."""
    return api.clock() + seconds


ACTIONS: Mapping[str, Callable[..., dict[str, object]]] = {
    "web_search": web_search,
    "web_fetch": web_fetch,
}


def run_script(name: str, stdin: bytes) -> dict[str, object]:
    """Run the script action name on the JSON input stdin holds, and return its result.

    A refusal is exit code 2, and a failed request exit code 1, each with no
    stdout and its reason on stderr. A success is exit code 0 with the
    action's data members. The result has no output budget: the core handles a
    result that passes its stdout cap.
    """
    arguments = json.loads(stdin)
    try:
        data = ACTIONS[name](arguments, os.environ)
    except RefusalError as refusal:
        return _outcome(REFUSAL_EXIT, f"{REFUSAL_PREFIX}{refusal}\n")
    except ApiError as failure:
        return _outcome(FAILURE_EXIT, f"{failure}\n")
    return {**_outcome(0, ""), **data}


def _outcome(exit_code: int, stderr: str) -> dict[str, object]:
    """Return a result with exit_code, no stdout, and stderr."""
    return {"exit_code": exit_code, "stdout": "", "stderr": stderr}

"""A fake ub.api.brightdata.com for the brightdata plugin's tests.

It runs in a container on the test's internal network, under the API host's
network alias, and serves TLS with a certificate the image's test CA signs for
that name.

It answers POST /request alone, and picks its answer by the request:

- a bearer token other than API_KEY: 401 with x-brd-error;
- the zone SERP_ZONE and a url whose query holds brd_json=1: 200 with
  Google's parsed JSON, whose organic results are two whole entries and one
  with no link;
- the zone UNLOCKER_ZONE: by the url's path, /missing answers the target's
  404, /large a markdown page of LARGE_PAGE_BYTES bytes, /short a body that
  stops SHORT_MISSING_BYTES short of its Content-Length and closes, and any
  other path the target's 200 with markdown that names the url and whether
  render was "true";
- any other zone: 403 with x-brd-error and x-brd-error-code;
- anything else: 400 with x-brd-error, or 404 off the API host or path.

It prints one JSON line for each request, once it has its answer: the method,
the Host header, the path with its query, the Authorization header or null,
the request's JSON body or null, and the answer's status. It prints serving
once its socket is bound.
"""

import json
import ssl
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ADDRESS = ("", 443)
CERTIFICATE_PATH = "/pki/server.crt"
KEY_PATH = "/pki/server.key"
API_HOST = "ub.api.brightdata.com"
API_PATH = "/request"
API_KEY = "test-brightdata-api-key"
SERP_ZONE = "test_serp"
UNLOCKER_ZONE = "test_unlocker"
LARGE_PAGE_LINE = b"0123456789abcde\n"
LARGE_PAGE_BYTES = 300_000
SHORT_BODY = b"a" * 100
SHORT_MISSING_BYTES = 900
ORGANIC = [
    {
        "title": "Example Domain",
        "link": "https://example.com/",
        "display_link": "example.com",
        "description": "This domain is for use in documentation examples.",
        "rank": 1,
        "global_rank": 1,
    },
    {
        "title": "Example - Wikipedia",
        "link": "https://en.wikipedia.org/wiki/Example",
        "display_link": "en.wikipedia.org",
        "description": "An example is a representative of a group.",
        "rank": 2,
        "global_rank": 2,
    },
    {
        "title": "A result with no link",
        "description": "An entry parsed without its link.",
        "rank": 3,
        "global_rank": 3,
    },
]


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    missing_bytes: int = 0


def bright_data_error(status: int, message: str, code: str | None = None) -> Answer:
    """Return an error Bright Data itself raises, in its x-brd-error headers."""
    headers = {"x-brd-error": message}
    if code is not None:
        headers["x-brd-error-code"] = code
    return Answer(status, message.encode(), headers)


def target_page(status: int, markdown: bytes) -> Answer:
    """Return a target's page, delivered raw, its status in x-brd-status-code."""
    return Answer(
        200,
        markdown,
        {"Content-Type": "text/markdown", "x-brd-status-code": str(status)},
    )


def search(url: str) -> Answer:
    """Answer a SERP request for url with Google's parsed JSON."""
    if parse_qs(urlsplit(url).query).get("brd_json") != ["1"]:
        return bright_data_error(400, "the fake answers only a brd_json=1 search")
    document = {"general": {"search_engine": "google"}, "organic": ORGANIC}
    return Answer(
        200, json.dumps(document).encode(), {"Content-Type": "application/json"}
    )


def unlock(url: str, render: object) -> Answer:
    """Answer an Unlocker request for url by its path."""
    match urlsplit(url).path:
        case "/missing":
            return target_page(404, b"# Not found\n\nThe page does not exist.\n")
        case "/large":
            lines = LARGE_PAGE_BYTES // len(LARGE_PAGE_LINE)
            return target_page(200, LARGE_PAGE_LINE * lines)
        case "/short":
            return Answer(
                200, SHORT_BODY, {"x-brd-status-code": "200"}, SHORT_MISSING_BYTES
            )
    rendered = "true" if render == "true" else "false"
    return target_page(
        200, f"# Fetched page\n\nurl: {url}\nrender: {rendered}\n".encode()
    )


def route(authorization: str | None, body: object) -> Answer:
    """Answer a POST /request that carries authorization and body."""
    if authorization != f"Bearer {API_KEY}":
        return bright_data_error(401, "invalid api key")
    if not (isinstance(body, dict) and isinstance(body.get("url"), str)):
        return bright_data_error(400, "the body names no url")
    zone = body.get("zone")
    if zone == SERP_ZONE:
        return search(body["url"])
    if zone == UNLOCKER_ZONE:
        return unlock(body["url"], body.get("render"))
    return bright_data_error(403, "zone not found", "zone_not_found")


def log_event(event: dict[str, object]) -> None:
    """Print event as one JSON line, for the test to read from the log."""
    print(json.dumps(event))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self) -> None:
        """Answer a POST by the request it carries."""
        body = self._body()
        authorization = self.headers.get("Authorization")
        if (self._host(), self.path) == (API_HOST, API_PATH):
            answer = route(authorization, body)
        else:
            answer = Answer(404, f"no {self._host()}{self.path}".encode())
        log_event(
            {
                "method": self.command,
                "host": self._host(),
                "path": self.path,
                "authorization": authorization,
                "body": body,
                "answer": answer.status,
            }
        )
        self._send(answer)

    def _host(self) -> str:
        return self.headers.get("Host", "").split(":", 1)[0]

    def _body(self) -> object:
        length = int(self.headers.get("Content-Length", "0"))
        if not length:
            return None
        try:
            return json.loads(self.rfile.read(length))
        except ValueError:
            return None

    def _send(self, answer: Answer) -> None:
        self.send_response(answer.status)
        for name, value in answer.headers.items():
            self.send_header(name, value)
        declared = len(answer.body) + answer.missing_bytes
        self.send_header("Content-Length", str(declared))
        if answer.missing_bytes:
            # Closing is what ends a body short of its declared length.
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(answer.body)


server = ThreadingHTTPServer(ADDRESS, Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERTIFICATE_PATH, KEY_PATH)
server.socket = context.wrap_socket(server.socket, server_side=True)
print("serving")
server.serve_forever()

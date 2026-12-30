"""A fake api.github.com and uploads.github.com for the tests that run the pinned gh.

It runs in a container on the test's internal network, under the network
aliases api.github.com and uploads.github.com, and serves TLS with a
certificate the image's test CA signs for both names. It prints serving once
its socket is bound.

Its GET answers serve run 1 of repository o/n: the run, its workflow, its jobs,
of which one failed, and the run's log archive. It answers two jobs' log
requests with a redirect to a host the test network cannot reach, so a client
that follows it fails.

On /graphql it answers gh's repository query, and the three requests gh's pr
edit sends for pull request 1: the pull-request lookup, the project-items
query, and the update. The lookup's answer names the pull request's
repository, which gh asks for when it attaches files. It refuses a lookup
that asks for the classic-Projects field projectCards with the error GitHub
gives for that field. It answers image_upload's UploadTarget query with the ID
that the lookup's answer gives for the repository, and with write access.

It serves the tags of repository o/n whose names start with v in two pages: a
GET of the matching refs for the prefix v answers refs/tags/v0.1.0 and
refs/tags/v0.2.0 with a Link header to page 2, and the same path with the query
page=2 answers refs/tags/v0.3.0. The prefix zz matches nothing and answers an
empty list. A POST to /repos/o/n/git/refs creates a ref: it prints the decoded
body under ref_create, answers 422 for refs/tags/v0.1.0, which exists, and
answers 201 for any other ref.

It serves runs 21 to 23 of repository o/n: a GET of run 21 answers event
pull_request, run 22 answers event push, and run 23 answers with no event
member. A POST to the rerun or rerun-failed-jobs path under each answers 201
with an empty object.

It serves pull requests 51 to 53 of repository o/n, each open and from o/n: a
GET of pull request 51 answers head branch release/next, 52 answers task/x,
and 53 answers release/race. A PUT to the merge path under each answers 200
with the merge commit when the body's sha is the head that pull request's
merge accepts, and 409 with the message GitHub gives for a head that moved
otherwise. The merge of 51 and of 52 accepts the head its GET answers. The
merge of 53 accepts another head than its GET answers, so it stands for a
push that lands between a client's read and its merge.

A POST to /user-attachments/assets uploads the file its name query parameter
names: upload-fails.png answers 422, and any other name answers 201 with the
asset URL https://github.com/user-attachments/assets/fake-<name>, where a hyphen
stands for each character that an asset's ID cannot hold.

It prints one JSON line for each request: its method and its path before any
query under request, and the variables of a GraphQL request, or null for any
other request, under variables. It prints one JSON line for each upload, with
the file's name and the request's Host and Authorization headers, one with the
upload's bytes as text under upload_bytes, and one with the whole request under
upload_request: its decoded query, its body as hex digits, and the headers that
UPLOAD_HEADERS names, null for one it lacks. It prints one JSON line for each
update, with the body it sets, one for each ref creation, with the decoded body,
and one for each merge, with the decoded body under merge. It answers any other
request with 404.

It holds the answer to a pull-request lookup whose GraphQL variable pr_number
is 2: it prints {"lookup_held": true}, then waits for the file
/tmp/release-lookup, for up to 30 seconds, so a test can act while gh waits.
"""

import io
import json
import re
import ssl
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

ADDRESS = ("", 443)
CERTIFICATE_PATH = "/pki/server.crt"
KEY_PATH = "/pki/server.key"
LOGS_PATH = "/repos/o/n/actions/runs/1/logs"
STEP_LOG_NAME = "build/1_test.txt"
STEP_LOG = "2026-01-01T00:00:00.0000000Z FAILED: expected 1, got 2\n"
JOB_LOG_REDIRECTS = {
    f"/repos/o/n/actions/jobs/{job_id}/logs": (
        f"https://results-receiver.invalid/job/{job_id}?sig=s"
    )
    for job_id in (1, 3)
}
JSON_ANSWERS: dict[str, object] = {
    "/repos/o/n/actions/runs/1": {
        "id": 1,
        "status": "completed",
        "jobs_url": "https://api.github.com/repos/o/n/actions/runs/1/jobs",
    },
    "/repos/o/n/actions/workflows/0": {},
    "/repos/o/n/actions/runs/1/jobs": {
        "jobs": [
            {
                "name": "build",
                "conclusion": "failure",
                "steps": [{"name": "test", "number": 1, "conclusion": "failure"}],
            }
        ]
    },
}
RUN_EVENTS: dict[int, dict[str, str]] = {
    21: {"event": "pull_request"},
    22: {"event": "push"},
    23: {},
}
RERUN_ENDPOINTS = ("rerun", "rerun-failed-jobs")
JSON_ANSWERS |= {
    f"/repos/o/n/actions/runs/{run_id}": {"id": run_id, "status": "completed"} | event
    for run_id, event in RUN_EVENTS.items()
}
RERUN_PATHS = {
    f"/repos/o/n/actions/runs/{run_id}/{endpoint}"
    for run_id in RUN_EVENTS
    for endpoint in RERUN_ENDPOINTS
}
MERGEABLE_PULL_REQUESTS: dict[int, tuple[str, str]] = {
    51: ("release/next", "a" * 40),
    52: ("task/x", "e" * 40),
    53: ("release/race", "b" * 40),
}
MOVED_HEADS = {53: "c" * 40}
JSON_ANSWERS |= {
    f"/repos/o/n/pulls/{number}": {
        "number": number,
        "state": "open",
        "head": {"ref": head_ref, "sha": head_sha, "repo": {"full_name": "o/n"}},
        "base": {"ref": "main", "repo": {"full_name": "o/n"}},
    }
    for number, (head_ref, head_sha) in MERGEABLE_PULL_REQUESTS.items()
}
MERGE_HEADS = {
    f"/repos/o/n/pulls/{number}/merge": MOVED_HEADS.get(number, head_sha)
    for number, (_, head_sha) in MERGEABLE_PULL_REQUESTS.items()
}
MERGE_COMMIT_SHA = "d" * 40
MERGED = {
    "merged": True,
    "sha": MERGE_COMMIT_SHA,
    "message": "Pull Request successfully merged",
}
HEAD_MODIFIED = {"message": "Head branch was modified. Review and try the merge again."}
NOT_FOUND = {"message": "Not Found"}
TAGS_PATH = "/repos/o/n/git/matching-refs/tags/"
TAG_PAGES_PATH = TAGS_PATH + "v"
NO_TAGS_PATH = TAGS_PATH + "zz"
NEXT_TAG_PAGE_LINK = (
    '<https://api.github.com/repos/o/n/git/matching-refs/tags/v?page=2>; rel="next"'
)
REFS_PATH = "/repos/o/n/git/refs"
EXISTING_REF = "refs/tags/v0.1.0"
REF_EXISTS = {"message": "Reference already exists"}
TAG_FIRST_PAGE = ("v0.1.0", "v0.2.0")
TAG_SECOND_PAGE = ("v0.3.0",)
TAG_SHA = "a" * 40
GRAPHQL_PATH = "/graphql"
REPOSITORY_QUERY = "query RepositoryInfo("
REPOSITORY = {
    "id": "R_1",
    "name": "n",
    "owner": {"login": "o"},
    "hasIssuesEnabled": True,
    "description": "",
    "hasWikiEnabled": False,
    "viewerPermission": "ADMIN",
    "defaultBranchRef": {"name": "main"},
    "parent": None,
    "mergeCommitAllowed": True,
    "rebaseMergeAllowed": True,
    "squashMergeAllowed": True,
}
PULL_REQUEST_QUERY = "query PullRequestByNumber("
PROJECT_CARDS_FIELD = "projectCards"
PROJECT_ITEMS_QUERY = "query PullRequestProjectItems("
UPDATE_MUTATION = "mutation PullRequestUpdate("
UPLOAD_TARGET_QUERY = "query UploadTarget("
REPOSITORY_DATABASE_ID = 1
UPLOAD_TARGET = {"databaseId": REPOSITORY_DATABASE_ID, "viewerPermission": "WRITE"}
PULL_REQUEST = {
    "id": "PR_1",
    "number": 1,
    "url": "https://github.com/o/n/pull/1",
    "title": "t",
    "body": "old",
    "baseRefName": "main",
    "author": {"login": "a"},
    "reviewRequests": {"nodes": []},
    "labels": {"nodes": [], "totalCount": 0},
    "assignedActors": {"nodes": [], "totalCount": 0},
    "milestone": None,
    "repository": {
        "id": "R_1",
        "name": "n",
        "nameWithOwner": "o/n",
        "databaseId": REPOSITORY_DATABASE_ID,
        "viewerPermission": "ADMIN",
    },
}
CLASSIC_PROJECTS_ERROR = {
    "data": {"repository": {"pullRequest": None}},
    "errors": [
        {
            "type": "DEPRECATED",
            "path": ["repository", "pullRequest", "projectCards"],
            "message": (
                "Projects (classic) is being deprecated in favor of the new"
                " Projects experience, see:"
                " https://github.blog/changelog/2024-05-23-sunset-notice-projects-classic/."
            ),
        }
    ],
}
PROJECT_ITEMS = {
    "data": {
        "repository": {
            "pullRequest": {
                "projectItems": {
                    "totalCount": 0,
                    "nodes": [],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
}
UPDATE_PAYLOAD = {
    "data": {"updatePullRequest": {"__typename": "UpdatePullRequestPayload"}}
}
UPLOAD_PATH = "/user-attachments/assets"
FAILING_UPLOAD_NAME = "upload-fails.png"
ASSET_URL_PREFIX = "https://github.com/user-attachments/assets/fake-"
NOT_IN_ASSET_ID = re.compile(r"[^A-Za-z0-9._-]")
UPLOAD_HEADERS = (
    "Host",
    "Authorization",
    "Accept",
    "Content-Type",
    "Content-Length",
    "Transfer-Encoding",
)
VALIDATION_FAILED = {"message": "Validation Failed"}
HELD_PULL_REQUEST_NUMBER = 2
LOOKUP_RELEASE_PATH = Path("/tmp/release-lookup")  # noqa: S108 - the test touches it in this container
LOOKUP_HOLD_SECONDS = 30
LOOKUP_POLL_SECONDS = 0.05


def logs_archive() -> bytes:
    """Return the run's log archive, a zip holding the one failed step's log."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(STEP_LOG_NAME, STEP_LOG)
    return buffer.getvalue()


def ref_answer(ref: str, sha: str) -> dict[str, object]:
    """Return GitHub's JSON for the ref ref, which points at the commit sha."""
    return {"ref": ref, "object": {"sha": sha, "type": "commit"}}


def tag_refs(names: tuple[str, ...]) -> list[dict[str, object]]:
    """Return GitHub's JSON for the tag refs of the tags names."""
    return [ref_answer(f"refs/tags/{name}", TAG_SHA) for name in names]


def graphql_answer(body: str) -> object | None:
    """Return the answer to the GraphQL request body, or None for one not known."""
    if REPOSITORY_QUERY in body:
        return {"data": {"repository": REPOSITORY}}
    if UPLOAD_TARGET_QUERY in body:
        return {"data": {"repository": UPLOAD_TARGET}}
    if PULL_REQUEST_QUERY in body:
        if PROJECT_CARDS_FIELD in body:
            return CLASSIC_PROJECTS_ERROR
        return {"data": {"repository": {"pullRequest": PULL_REQUEST}}}
    if PROJECT_ITEMS_QUERY in body:
        return PROJECT_ITEMS
    if UPDATE_MUTATION in body:
        return UPDATE_PAYLOAD
    return None


def log_event(event: dict[str, object]) -> None:
    """Print event as one JSON line, for the test to read from the log."""
    print(json.dumps(event))


def hold_lookup() -> None:
    """Log the hold, then return once the release file exists or the hold times out."""
    log_event({"lookup_held": True})
    deadline = time.monotonic() + LOOKUP_HOLD_SECONDS
    while not LOOKUP_RELEASE_PATH.exists() and time.monotonic() < deadline:
        time.sleep(LOOKUP_POLL_SECONDS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Answer a GET by its path; the tag pages also read the query's page."""
        path, _, query = self.path.partition("?")
        log_event({"request": f"GET {path}", "variables": None})
        if path == TAG_PAGES_PATH:
            self._answer_tag_page(parse_qs(query))
        elif path == NO_TAGS_PATH:
            self._send_json(200, [])
        elif path == LOGS_PATH:
            self._send(200, "application/zip", logs_archive())
        elif path in JOB_LOG_REDIRECTS:
            self._send_redirect(JOB_LOG_REDIRECTS[path])
        elif path in JSON_ANSWERS:
            self._send_json(200, JSON_ANSWERS[path])
        else:
            self._send_json(404, NOT_FOUND)

    def do_POST(self) -> None:
        """Answer uploads, GraphQL, ref creation, and re-runs; any other gets 404."""
        body = self._read_body()
        path, _, query = self.path.partition("?")
        variables = json.loads(body).get("variables") if path == GRAPHQL_PATH else None
        log_event({"request": f"POST {path}", "variables": variables})
        if path == UPLOAD_PATH:
            self._answer_upload(parse_qs(query, keep_blank_values=True), body)
        elif path == GRAPHQL_PATH:
            self._answer_graphql(body.decode())
        elif path == REFS_PATH:
            self._answer_ref_create(json.loads(body))
        elif path in RERUN_PATHS:
            self._send_json(201, {})
        else:
            self._send_json(404, NOT_FOUND)

    def do_PUT(self) -> None:
        """Answer a pull request's merge by the head it names; any other gets 404."""
        body = self._read_body()
        path = self.path.partition("?")[0]
        log_event({"request": f"PUT {path}", "variables": None})
        if path in MERGE_HEADS:
            self._answer_merge(MERGE_HEADS[path], json.loads(body))
        else:
            self._send_json(404, NOT_FOUND)

    def _answer_tag_page(self, query: dict[str, list[str]]) -> None:
        if "2" in query.get("page", []):
            self._send_json(200, tag_refs(TAG_SECOND_PAGE))
        else:
            self._send_json(
                200,
                tag_refs(TAG_FIRST_PAGE),
                headers={"Link": NEXT_TAG_PAGE_LINK},
            )

    def _answer_ref_create(self, body: dict[str, str]) -> None:
        log_event({"ref_create": body})
        if body["ref"] == EXISTING_REF:
            self._send_json(422, REF_EXISTS)
        else:
            self._send_json(201, ref_answer(body["ref"], body["sha"]))

    def _answer_merge(self, head_sha: str, body: dict[str, str]) -> None:
        log_event({"merge": body})
        if body.get("sha") == head_sha:
            self._send_json(200, MERGED)
        else:
            self._send_json(409, HEAD_MODIFIED)

    def _read_body(self) -> bytes:
        """Return the request body, whether it is sized or chunked."""
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            return self._read_chunked_body()
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def _read_chunked_body(self) -> bytes:
        """Return a chunked request body, reading through its trailer."""
        chunks = []
        while size := int(self.rfile.readline().split(b";", 1)[0], 16):
            chunks.append(self.rfile.read(size))
            self.rfile.readline()
        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
            pass
        return b"".join(chunks)

    def _answer_upload(self, query: dict[str, list[str]], body: bytes) -> None:
        name = query.get("name", [""])[0]
        log_event(
            {
                "upload": name,
                "host": self.headers.get("Host"),
                "authorization": self.headers.get("Authorization"),
            }
        )
        log_event({"upload_bytes": body.decode(errors="replace")})
        log_event(
            {
                "upload_request": {
                    "query": query,
                    "body": body.hex(),
                    "headers": {
                        header: self.headers.get(header) for header in UPLOAD_HEADERS
                    },
                }
            }
        )
        if name == FAILING_UPLOAD_NAME:
            self._send_json(422, VALIDATION_FAILED)
        else:
            asset_id = NOT_IN_ASSET_ID.sub("-", name)
            self._send_json(201, {"url": ASSET_URL_PREFIX + asset_id})

    def _answer_graphql(self, body: str) -> None:
        if UPDATE_MUTATION in body:
            log_event(
                {"update_body": json.loads(body)["variables"]["input"].get("body")}
            )
        if (
            PULL_REQUEST_QUERY in body
            and json.loads(body)["variables"].get("pr_number")
            == HELD_PULL_REQUEST_NUMBER
        ):
            hold_lookup()
        answer = graphql_answer(body)
        if answer is None:
            self._send_json(404, NOT_FOUND)
        else:
            self._send_json(200, answer)

    def _send_json(
        self, status: int, document: object, headers: dict[str, str] | None = None
    ) -> None:
        self._send(status, "application/json", json.dumps(document).encode(), headers)

    def _send_redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(
        self,
        status: int,
        content_type: str,
        body: bytes,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(ADDRESS, Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERTIFICATE_PATH, KEY_PATH)
server.socket = context.wrap_socket(server.socket, server_side=True)
print("serving")
server.serve_forever()

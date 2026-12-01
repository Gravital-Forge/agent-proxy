"""A fake console.neon.tech for the neon plugin's tests.

It runs in a container on the test's internal network, under the API host's
network alias, and serves TLS with a certificate the image's test CA signs for
that name.

It keeps its state in memory: the parent branch br-main-123456, named main,
and each branch a POST creates. Each operation an answer lists answers running
when it is scheduled and on its first poll, and finished after. A role's
password on a branch is <branch id>-password-<resets>, and the connection URI
holds the branch's current password. A connection URI read for the role
fail_uri answers 500. The branch list filters by the search text, in name or
id. A DELETE of an unknown branch answers 404.

It prints one JSON line for each request, once it has its answer: the method,
the Host header, the path with its query, the Authorization header or null,
the request's JSON body or null, the answer's status, an operation poll's
answered status or null, and the branches held after the request. It answers
an unknown host or path with 404, and a HEAD, PUT, or PATCH with 405. It
prints serving once its socket is bound.
"""

import json
import secrets
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ADDRESS = ("", 443)
CERTIFICATE_PATH = "/pki/server.crt"
KEY_PATH = "/pki/server.key"
API_HOST = "console.neon.tech"
API_PREFIX = "/api/v2/"
FAIL_URI_ROLE = "fail_uri"
URI_QUERY_PARAMETERS = ("branch_id", "database_name", "role_name")

type Answer = tuple[int, dict[str, object]]

lock = threading.Lock()
branches: dict[str, dict[str, object]] = {
    "br-main-123456": {"id": "br-main-123456", "name": "main"}
}
password_resets: dict[tuple[str, str], int] = {}
operation_polls: dict[str, int] = {}


def error(status: int, message: str, code: str = "FAKE_ERROR") -> Answer:
    """Return an error answer with status, in Neon's code and message form."""
    return status, {"code": code, "message": message}


def schedule(action: str, branch_id: str) -> dict[str, object]:
    """Return a new operation on branch_id, running until its second poll."""
    operation_id = f"op-{secrets.token_hex(8)}"
    operation_polls[operation_id] = 0
    return {
        "id": operation_id,
        "action": action,
        "branch_id": branch_id,
        "status": "running",
    }


def create_branch(body: object) -> Answer:
    """Create the branch body names, from a parent the fake holds."""
    match body:
        case {
            "branch": {
                "parent_id": str(parent_id),
                "name": str(name),
                "expires_at": str(expires_at),
            },
            "endpoints": [{"type": "read_write"}],
        } if parent_id in branches:
            pass
        case _:
            return error(400, "the body is not a branch from a known parent")
    branch_id = f"br-{secrets.token_hex(4)}"
    branch = {
        "id": branch_id,
        "name": name,
        "parent_id": parent_id,
        "expires_at": expires_at,
    }
    branches[branch_id] = branch
    return 201, {
        "branch": branch,
        "operations": [
            schedule("create_branch", branch_id),
            schedule("start_compute", branch_id),
        ],
    }


def list_branches(query: dict[str, list[str]]) -> Answer:
    """List the branches whose name or id holds the search text."""
    search = query.get("search", [""])[0]
    return 200, {
        "branches": [
            branch
            for branch in branches.values()
            if search in str(branch["name"]) or search in str(branch["id"])
        ]
    }


def delete_branch(branch_id: str) -> Answer:
    """Delete branch_id, or answer 404 when the fake holds no such branch."""
    branch = branches.pop(branch_id, None)
    if branch is None:
        return error(404, f"branch {branch_id} not found", "BRANCH_NOT_FOUND")
    return 200, {
        "branch": branch,
        "operations": [schedule("suspend_compute", branch_id)],
    }


def reset_password(branch_id: str, role_name: str) -> Answer:
    """Set role_name's next password on branch_id, and answer it."""
    if branch_id not in branches:
        return error(404, f"branch {branch_id} not found", "BRANCH_NOT_FOUND")
    resets = password_resets.get((branch_id, role_name), 0) + 1
    password_resets[branch_id, role_name] = resets
    return 200, {
        "role": {
            "branch_id": branch_id,
            "name": role_name,
            "password": password(branch_id, role_name),
        },
        "operations": [schedule("apply_config", branch_id)],
    }


def password(branch_id: str, role_name: str) -> str:
    """Return role_name's current password on branch_id."""
    resets = password_resets.get((branch_id, role_name), 0)
    return f"{branch_id}-password-{resets}"


def connection_uri(query: dict[str, list[str]]) -> Answer:
    """Answer the URI of the branch, database, and role the query names."""
    if any(name not in query for name in URI_QUERY_PARAMETERS):
        return error(400, "branch_id, database_name, and role_name are required")
    branch_id, database_name, role_name = (
        query[name][0] for name in URI_QUERY_PARAMETERS
    )
    if role_name == FAIL_URI_ROLE:
        return error(500, "the fake fails this role's URI", "FAKE_FAILURE")
    if branch_id not in branches:
        return error(404, f"branch {branch_id} not found", "BRANCH_NOT_FOUND")
    return 200, {
        "uri": (
            f"postgresql://{role_name}:{password(branch_id, role_name)}"
            f"@ep-{branch_id}.fake-neon.test/{database_name}?sslmode=require"
        )
    }


def poll_operation(operation_id: str) -> Answer:
    """Answer the operation, running on its first poll and finished after."""
    if operation_id not in operation_polls:
        return error(404, f"operation {operation_id} not found")
    operation_polls[operation_id] += 1
    status = "running" if operation_polls[operation_id] == 1 else "finished"
    return 200, {"operation": {"id": operation_id, "status": status}}


def route(method: str, path: str, query: dict[str, list[str]], body: object) -> Answer:
    """Answer method on path, a path under API_PREFIX, by the fake's state."""
    match method, path.removeprefix(API_PREFIX).split("/"):
        case "POST", ["projects", _, "branches"]:
            return create_branch(body)
        case "GET", ["projects", _, "branches"]:
            return list_branches(query)
        case "DELETE", ["projects", _, "branches", branch_id]:
            return delete_branch(branch_id)
        case "POST", [
            "projects",
            _,
            "branches",
            branch_id,
            "roles",
            role_name,
            "reset_password",
        ]:
            return reset_password(branch_id, role_name)
        case "GET", ["projects", _, "connection_uri"]:
            return connection_uri(query)
        case "GET", ["projects", _, "operations", operation_id]:
            return poll_operation(operation_id)
    return error(404, f"no {method} {path}")


def log_event(event: dict[str, object]) -> None:
    """Print event as one JSON line, for the test to read from the log."""
    print(json.dumps(event))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        """Answer a GET by the fake's state."""
        self._answer()

    def do_POST(self) -> None:
        """Answer a POST by the fake's state."""
        self._answer()

    def do_DELETE(self) -> None:
        """Answer a DELETE by the fake's state."""
        self._answer()

    def do_HEAD(self) -> None:
        """Refuse a HEAD."""
        self._refuse_method()

    def do_PUT(self) -> None:
        """Refuse a PUT."""
        self._refuse_method()

    def do_PATCH(self) -> None:
        """Refuse a PATCH."""
        self._refuse_method()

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

    def _answer(self) -> None:
        url = urlsplit(self.path)
        body = self._body()
        with lock:
            if self._host() == API_HOST and url.path.startswith(API_PREFIX):
                status, document = route(
                    self.command, url.path, parse_qs(url.query), body
                )
            else:
                status, document = error(404, f"no {self._host()}{url.path}")
            self._log_request(body, status, document)
        self._send_json(status, document)

    def _log_request(
        self, body: object, status: int, document: dict[str, object]
    ) -> None:
        operation = document.get("operation")
        log_event(
            {
                "method": self.command,
                "host": self._host(),
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
                "answer": status,
                "operation_status": (
                    operation["status"] if isinstance(operation, dict) else None
                ),
                "branches": [
                    {"id": branch["id"], "name": branch["name"]}
                    for branch in branches.values()
                ],
            }
        )

    def _refuse_method(self) -> None:
        self._log_request(None, 405, {})
        self.close_connection = True
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _send_json(self, status: int, document: dict[str, object]) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


server = ThreadingHTTPServer(ADDRESS, Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERTIFICATE_PATH, KEY_PATH)
server.socket = context.wrap_socket(server.socket, server_side=True)
print("serving")
server.serve_forever()

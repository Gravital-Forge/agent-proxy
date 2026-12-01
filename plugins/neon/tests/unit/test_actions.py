import http
import io
import json
import os
import stat
import urllib.request
import urllib.response
from collections.abc import Iterator
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from agent_proxy.plugins import ScriptAction, parse_manifest, schema_validator
from neon_plugin import actions, api

BASE = "https://console.neon.tech/api/v2"
TOKEN = "unit-neon-key"
PROJECT = "/projects/example-project-123456"
BRANCHES = f"{PROJECT}/branches"
PARENT_ID = "br-example-parent-123456"
NOW = datetime(2026, 11, 30, 10, 15, 0, 123456, tzinfo=UTC)
NAME = "e2e-run-20261130t101500z-a1b2c3"
EXPIRES_AT = "2026-11-30T12:15:00Z"
BRANCH_ID = "br-new-branch-1"
DELETE_PATH = f"{BRANCHES}/{BRANCH_ID}"
RESET_PATH = f"{BRANCHES}/{BRANCH_ID}/roles/app_owner/reset_password"
URI_QUERY = {
    "branch_id": BRANCH_ID,
    "database_name": "app-db",
    "role_name": "app_owner",
}
URI_PATH = f"{PROJECT}/connection_uri?{urlencode(URI_QUERY)}"
SEARCH_PATH = f"{BRANCHES}?{urlencode({'search': NAME})}"
PASSWORD = "unit-pass/w%rd:9f8e"
QUOTED_PASSWORD = quote(PASSWORD, safe="")
URI = f"postgresql://app_owner:{QUOTED_PASSWORD}@ep-unit-1.example.test/app-db"
SECRETS = (PASSWORD, QUOTED_PASSWORD, URI)
START = 1000.0
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
MANIFEST_PATH = Path(__file__).parents[2] / "manifest.json"
OUTPUT_SCHEMAS = {
    name: action.output_schema
    for name, action in parse_manifest(MANIFEST_PATH.read_bytes()).actions.items()
    if isinstance(action, ScriptAction)
}

type Body = dict[str, object] | bytes
type Answer = tuple[int, Body]


class FakeClock:
    """A monotonic clock that moves when something sleeps or a request is sent."""

    def __init__(self) -> None:
        """Start at START, with no sleeps and requests that take no time."""
        self.now = START
        self.sleeps: list[float] = []
        self.request_seconds = 0.0

    def monotonic(self) -> float:
        """Return the current time."""
        return self.now

    def sleep(self, seconds: float) -> None:
        """Record seconds, and move the time on by them."""
        self.sleeps.append(seconds)
        self.now += seconds


class FakeNeon(urllib.request.HTTPSHandler):
    """An HTTPS handler that answers from a table and records each request."""

    def __init__(self, clock: FakeClock) -> None:
        """Start with no answers and no requests."""
        super().__init__()
        self.clock = clock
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
        self.clock.now += self.clock.request_seconds
        queue = self.answers.get(
            (req.get_method(), path), [(404, {"code": "", "message": "not found"})]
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
def root(tmp_path: Path) -> Path:
    """The grant's one root, an empty directory."""
    directory = tmp_path / "neon-env"
    directory.mkdir()
    return directory


@pytest.fixture
def neon(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, root: Path
) -> Iterator[FakeNeon]:
    """Put a FakeNeon in every opener, and set the grant's env and the key.

    The wall clock reads NOW, the random suffix is a1b2c3, and the umask is
    0o022.
    """
    fake = FakeNeon(clock)
    build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: build_opener(*handlers, fake),
    )
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "NEON_API_KEY": TOKEN,
        "NEON_PROJECT_ID": "example-project-123456",
        "NEON_PARENT_BRANCH_ID": PARENT_ID,
        "NEON_BRANCH_PREFIX": "e2e-run",
        "NEON_BRANCH_TTL_MINUTES": "120",
        "NEON_ROLE_NAME": "app_owner",
        "NEON_DATABASE_NAME": "app-db",
        "AGENT_PROXY_ROOTS": json.dumps([str(root)]),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(actions, "wall_clock", lambda: NOW)
    monkeypatch.setattr(actions, "token_hex", {3: "a1b2c3"}.__getitem__)
    previous_umask = os.umask(0o022)
    yield fake
    os.umask(previous_umask)


def _operation(operation_id: str, action: str, status: str) -> dict[str, object]:
    return {"id": operation_id, "action": action, "status": status}


def _operation_answer(operation_id: str, action: str, status: str) -> Answer:
    return (200, {"operation": _operation(operation_id, action, status)})


def _serve_create(neon: FakeNeon) -> None:
    """Answer every request of a create that succeeds."""
    neon.answer(
        "POST",
        BRANCHES,
        (
            201,
            {
                "branch": {"id": BRANCH_ID, "name": NAME},
                "operations": [
                    _operation("op-create-1", "create_branch", "running"),
                    _operation("op-start-1", "start_compute", "scheduling"),
                ],
            },
        ),
    )
    neon.answer(
        "GET",
        f"{PROJECT}/operations/op-create-1",
        _operation_answer("op-create-1", "create_branch", "finished"),
    )
    neon.answer(
        "GET",
        f"{PROJECT}/operations/op-start-1",
        _operation_answer("op-start-1", "start_compute", "running"),
        _operation_answer("op-start-1", "start_compute", "finished"),
    )
    neon.answer(
        "POST",
        RESET_PATH,
        (
            200,
            {
                "role": {"name": "app_owner", "password": PASSWORD},
                "operations": [_operation("op-reset-1", "apply_config", "running")],
            },
        ),
    )
    neon.answer(
        "GET",
        f"{PROJECT}/operations/op-reset-1",
        _operation_answer("op-reset-1", "apply_config", "skipped"),
    )
    neon.answer("GET", URI_PATH, (200, {"uri": URI}))
    _serve_branch_list(neon, {"id": BRANCH_ID, "name": NAME})
    neon.answer("DELETE", DELETE_PATH, (200, {"branch": {"id": BRANCH_ID}}))


def _serve_branch_list(neon: FakeNeon, *branches: dict[str, object]) -> None:
    neon.answer("GET", SEARCH_PATH, (200, {"branches": list(branches)}))


def _call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    """Run the action, and check its result against the manifest's output_schema.

    No result may hold the password or the URI.
    """
    result = actions.run_script(name, json.dumps(arguments).encode())
    assert schema_validator(OUTPUT_SCHEMAS[name]).is_valid(result)
    serialized = json.dumps(result)
    assert not [secret for secret in SECRETS if secret in serialized]
    return result


def _success(**data: object) -> dict[str, object]:
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def _failure(stderr: str) -> dict[str, object]:
    return {"exit_code": 1, "stdout": "", "stderr": f"{stderr}\n"}


def _refusal(stderr: str) -> dict[str, object]:
    return {"exit_code": 2, "stdout": "", "stderr": f"neon plugin refused: {stderr}\n"}


def _branch(root: Path) -> dict[str, object]:
    return {
        "branch": {
            "name": NAME,
            "id": BRANCH_ID,
            "expires_at": EXPIRES_AT,
            "env_file": str(root / f"{NAME}.env"),
        }
    }


DELETED = f"; the branch {NAME} was deleted"
CLEANUP_REQUESTS = [("GET", SEARCH_PATH), ("DELETE", DELETE_PATH)]


def test_the_actions_are_create_and_delete() -> None:
    """ACTIONS names exactly the two branch actions."""
    assert set(actions.ACTIONS) == {"branch_create", "branch_delete"}


def test_create_makes_a_branch_and_writes_its_uri_to_the_env_file(
    neon: FakeNeon, clock: FakeClock, root: Path
) -> None:
    """A create posts, waits, resets, reads the URI, and writes it to the root."""
    _serve_create(neon)

    result = _call("branch_create", {})

    assert result == _success(**_branch(root))
    assert neon.seen == [
        ("POST", BRANCHES),
        ("GET", f"{PROJECT}/operations/op-create-1"),
        ("GET", f"{PROJECT}/operations/op-start-1"),
        ("GET", f"{PROJECT}/operations/op-start-1"),
        ("POST", RESET_PATH),
        ("GET", f"{PROJECT}/operations/op-reset-1"),
        ("GET", URI_PATH),
    ]
    assert clock.sleeps == [1, 1, 1, 1]
    env_file = root / f"{NAME}.env"
    assert env_file.read_text() == f"DATABASE_URL='{URI}'\n"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o640


def test_create_posts_the_parent_the_name_the_expiry_and_an_endpoint(
    neon: FakeNeon,
) -> None:
    """The branch's body names the grant's parent, the name, and the expiry."""
    _serve_create(neon)

    _call("branch_create", {})

    assert neon.bodies[0] == {
        "branch": {"parent_id": PARENT_ID, "name": NAME, "expires_at": EXPIRES_AT},
        "endpoints": [{"type": "read_write"}],
    }
    assert neon.bodies[4] is None


def test_create_waits_for_no_operation_that_is_already_done(
    neon: FakeNeon, clock: FakeClock, root: Path
) -> None:
    """An answer with finished operations, or none, is followed at once."""
    _serve_create(neon)
    neon.answer(
        "POST",
        BRANCHES,
        (
            201,
            {
                "branch": {"id": BRANCH_ID, "name": NAME},
                "operations": [_operation("op-create-1", "create_branch", "finished")],
            },
        ),
    )
    neon.answer("POST", RESET_PATH, (200, {"role": {"password": PASSWORD}}))

    assert _call("branch_create", {}) == _success(**_branch(root))
    assert neon.seen == [("POST", BRANCHES), ("POST", RESET_PATH), ("GET", URI_PATH)]
    assert clock.sleeps == []


def test_create_refuses_without_the_grant_settings_before_any_request(
    neon: FakeNeon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant env missing a setting is a refusal, and nothing is sent."""
    monkeypatch.delenv("NEON_PROJECT_ID")

    assert _call("branch_create", {}) == _refusal("NEON_PROJECT_ID is not set")
    assert neon.seen == []


def test_create_refuses_without_the_key_and_cleans_up_nothing(
    neon: FakeNeon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing key refuses before the first request, so no branch exists."""
    _serve_create(neon)
    monkeypatch.delenv("NEON_API_KEY")

    assert _call("branch_create", {}) == _refusal("NEON_API_KEY is not set")
    assert neon.seen == []


def test_a_failed_post_finds_no_branch_to_delete(neon: FakeNeon, root: Path) -> None:
    """A create whose post failed looks for the branch, finds none, and says so."""
    _serve_create(neon)
    neon.answer("POST", BRANCHES, (500, {"code": "", "message": "boom"}))
    _serve_branch_list(neon, {"id": "br-other", "name": f"{NAME}-x"})

    assert _call("branch_create", {}) == _failure(
        f'POST {BRANCHES} answered 500: {{"code": "", "message": "boom"}}'
        f"; no branch {NAME} was found to delete"
    )
    assert neon.seen == [("POST", BRANCHES), ("GET", SEARCH_PATH)]
    assert list(root.iterdir()) == []


def test_a_failed_operation_deletes_the_branch(neon: FakeNeon) -> None:
    """An operation that ends failed fails the call, and the branch is deleted."""
    _serve_create(neon)
    neon.answer(
        "GET",
        f"{PROJECT}/operations/op-start-1",
        _operation_answer("op-start-1", "start_compute", "failed"),
    )

    assert _call("branch_create", {}) == _failure(
        f"operation op-start-1 (start_compute) ended failed{DELETED}"
    )
    assert neon.seen[-2:] == CLEANUP_REQUESTS


@pytest.mark.parametrize(
    "operation",
    [{"id": "op-start-1", "action": "start_compute"}, {"status": 7}, "finished"],
)
def test_a_poll_that_answers_no_status_fails_at_once(
    neon: FakeNeon, clock: FakeClock, operation: object
) -> None:
    """A poll answer with no string status fails without polling again."""
    _serve_create(neon)
    neon.answer(
        "GET", f"{PROJECT}/operations/op-start-1", (200, {"operation": operation})
    )

    assert _call("branch_create", {}) == _failure(
        f"GET {PROJECT}/operations/op-start-1 answered no operation status{DELETED}"
    )
    assert neon.seen.count(("GET", f"{PROJECT}/operations/op-start-1")) == 1
    assert clock.sleeps == [1.0, 1.0]


@pytest.mark.parametrize("status", ["error", "cancelled"])
def test_an_operation_answered_failed_at_once_deletes_the_branch(
    neon: FakeNeon, clock: FakeClock, status: str
) -> None:
    """An operation already failed in the create's answer is not polled."""
    _serve_create(neon)
    neon.answer(
        "POST",
        BRANCHES,
        (
            201,
            {
                "branch": {"id": BRANCH_ID, "name": NAME},
                "operations": [_operation("op-create-1", "create_branch", status)],
            },
        ),
    )

    assert _call("branch_create", {}) == _failure(
        f"operation op-create-1 (create_branch) ended {status}{DELETED}"
    )
    assert neon.seen == [("POST", BRANCHES), *CLEANUP_REQUESTS]
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"branch": {"id": "br-1/../x"}}, "a Neon answer holds an id"),
        ({"branch": {}}, "a Neon answer holds an id"),
        (
            {"branch": {"id": BRANCH_ID}, "operations": {"id": "op-1"}},
            f"POST {BRANCHES} answered operations that are not a list",
        ),
        (
            {"branch": {"id": BRANCH_ID}, "operations": [{"id": "op/1"}]},
            "a Neon answer holds an id",
        ),
    ],
)
def test_a_malformed_create_answer_deletes_the_branch(
    neon: FakeNeon, answer: dict[str, object], reason: str
) -> None:
    """A create answer with an unsafe id or no operations list fails and cleans up."""
    _serve_create(neon)
    neon.answer("POST", BRANCHES, (201, answer))

    result = _call("branch_create", {})

    assert result["exit_code"] == 1
    assert str(result["stderr"]).startswith(reason)
    assert str(result["stderr"]).endswith(f"{DELETED}\n")


def test_a_failed_reset_deletes_the_branch(neon: FakeNeon) -> None:
    """A reset that fails is cleaned up, and its reason is the failure's."""
    _serve_create(neon)
    neon.answer("POST", RESET_PATH, (500, b"no"))

    assert _call("branch_create", {}) == _failure(
        f"POST {RESET_PATH} answered 500: no{DELETED}"
    )
    assert neon.seen[-2:] == CLEANUP_REQUESTS


@pytest.mark.parametrize(
    "answer", [{}, {"role": {}}, {"role": {"password": ""}}, {"role": "x"}]
)
def test_a_reset_with_no_password_deletes_the_branch(
    neon: FakeNeon, answer: dict[str, object]
) -> None:
    """A reset that answers no password fails without quoting the answer."""
    _serve_create(neon)
    neon.answer("POST", RESET_PATH, (200, answer))

    assert _call("branch_create", {}) == _failure(
        f"POST {RESET_PATH} answered no role password{DELETED}"
    )


def test_a_failed_uri_read_deletes_the_branch(neon: FakeNeon, root: Path) -> None:
    """A connection URI read that fails is cleaned up, and no file is written."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (500, b"down"))

    assert _call("branch_create", {}) == _failure(
        f"GET {PROJECT}/connection_uri answered 500: down{DELETED}"
    )
    assert neon.seen[-2:] == CLEANUP_REQUESTS
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("answer", [{}, {"uri": 7}])
def test_a_uri_read_with_no_uri_deletes_the_branch(
    neon: FakeNeon, answer: dict[str, object]
) -> None:
    """An answer without a URI string fails the call."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (200, answer))

    assert _call("branch_create", {}) == _failure(
        f"GET {PROJECT}/connection_uri answered no uri{DELETED}"
    )


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://app_owner:parent-password@ep-unit-1.example.test/app-db",
        "postgresql://app_owner@ep-unit-1.example.test/app-db",
        f"postgresql://app_owner:{PASSWORD}x@ep-unit-1.example.test/app-db",
    ],
)
def test_a_uri_with_another_password_deletes_the_branch(
    neon: FakeNeon, root: Path, uri: str
) -> None:
    """A URI whose password is not the reset's fails, and no file is written."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (200, {"uri": uri}))

    assert _call("branch_create", {}) == _failure(
        f"the connection URI's password is not the one the reset set{DELETED}"
    )
    assert list(root.iterdir()) == []


def test_a_uri_that_does_not_parse_deletes_the_branch(neon: FakeNeon) -> None:
    """A URI that urllib cannot split fails without quoting it."""
    _serve_create(neon)
    neon.answer(
        "GET", URI_PATH, (200, {"uri": f"postgresql://u:{QUOTED_PASSWORD}@[ep/db"})
    )

    assert _call("branch_create", {}) == _failure(
        f"the connection URI is not a URL{DELETED}"
    )


@pytest.mark.parametrize("character", ["'", "\r", "\n", "\0"])
def test_a_uri_with_a_forbidden_character_deletes_the_branch(
    neon: FakeNeon, root: Path, character: str
) -> None:
    """A URI the env file's quoting cannot carry fails, and no file is written."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (200, {"uri": f"{URI}?x={character}"}))

    assert _call("branch_create", {}) == _failure(
        "the connection URI holds a quote, a CR, an LF, or a NUL, which the env "
        f"file cannot carry{DELETED}"
    )
    assert list(root.iterdir()) == []


def test_an_existing_env_file_is_kept_and_the_branch_deleted(
    neon: FakeNeon, root: Path
) -> None:
    """O_EXCL refuses a file already at the env file's path, and leaves it."""
    _serve_create(neon)
    env_file = root / f"{NAME}.env"
    env_file.write_text("kept\n")

    result = _call("branch_create", {})

    assert result == _failure(f"[Errno 17] File exists: '{env_file}'{DELETED}")
    assert env_file.read_text() == "kept\n"
    assert neon.seen[-2:] == CLEANUP_REQUESTS


def test_a_symlink_at_the_env_file_path_is_not_followed(
    neon: FakeNeon, root: Path, tmp_path: Path
) -> None:
    """A link at the env file's path fails the call, and its target is untouched."""
    _serve_create(neon)
    target = tmp_path / "target"
    (root / f"{NAME}.env").symlink_to(target)

    result = _call("branch_create", {})

    assert result["exit_code"] == 1
    assert str(result["stderr"]).endswith(f"{DELETED}\n")
    assert not target.exists()


def test_a_missing_root_fails_and_deletes_the_branch(
    neon: FakeNeon, root: Path
) -> None:
    """A root that is gone is an OSError, a failure that cleans up."""
    _serve_create(neon)
    root.rmdir()

    assert _call("branch_create", {}) == _failure(
        f"[Errno 2] No such file or directory: '{root / f'{NAME}.env'}'{DELETED}"
    )


def test_a_failed_write_removes_the_env_file(
    neon: FakeNeon, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that fails after the file is created removes the file it made."""
    _serve_create(neon)

    class FullFile(io.BytesIO):
        """A file whose every write finds the device full."""

        def write(self, _data: object) -> int:
            """Fail as a full device does."""
            raise OSError(28, "No space left on device")

    def full_file(fd: int, _mode: str) -> FullFile:
        os.close(fd)
        return FullFile()

    monkeypatch.setattr(actions.os, "fdopen", full_file)

    assert _call("branch_create", {}) == _failure(
        f"[Errno 28] No space left on device{DELETED}"
    )
    assert list(root.iterdir()) == []


def test_a_failed_cleanup_names_both_failures_and_the_expiry(neon: FakeNeon) -> None:
    """A delete that fails too is reported beside the expiry that ends the branch."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (500, b"down"))
    neon.answer("DELETE", DELETE_PATH, (500, b"stuck"))

    assert _call("branch_create", {}) == _failure(
        f"GET {PROJECT}/connection_uri answered 500: down"
        f"; deleting the branch failed too: DELETE {DELETE_PATH} answered 500: stuck"
        f"; Neon deletes it at {EXPIRES_AT}"
    )


def test_a_cleanup_that_finds_two_branches_deletes_neither(neon: FakeNeon) -> None:
    """Two branches with the name fail the cleanup, and neither is deleted."""
    _serve_create(neon)
    neon.answer("GET", URI_PATH, (500, b"down"))
    _serve_branch_list(
        neon, {"id": BRANCH_ID, "name": NAME}, {"id": "br-twin", "name": NAME}
    )

    assert _call("branch_create", {}) == _failure(
        f"GET {PROJECT}/connection_uri answered 500: down"
        f"; deleting the branch failed too: 2 branches are named {NAME!r}"
        f"; Neon deletes it at {EXPIRES_AT}"
    )
    assert ("DELETE", DELETE_PATH) not in neon.seen


def test_an_operation_running_at_the_deadline_is_cleaned_up_on_its_own_deadline(
    neon: FakeNeon, clock: FakeClock
) -> None:
    """The cleanup runs under its own 60 seconds, after the main 200 have gone.

    Each request takes a second, so no request could start under the main
    deadline by the time the cleanup's busy delete is retried.
    """
    _serve_create(neon)
    clock.request_seconds = 1.0
    neon.answer(
        "GET",
        f"{PROJECT}/operations/op-start-1",
        _operation_answer("op-start-1", "start_compute", "running"),
    )
    neon.answer(
        "DELETE",
        DELETE_PATH,
        (423, b"locked"),
        (200, {"branch": {"id": BRANCH_ID}}),
    )

    result = _call("branch_create", {})

    assert result == _failure(
        "operation op-start-1 (start_compute) was still running at its deadline"
        f"{DELETED}"
    )
    assert neon.seen[-3:] == [*CLEANUP_REQUESTS, ("DELETE", DELETE_PATH)]
    assert clock.sleeps[-1] == 0.5
    assert START + 200 < clock.now <= START + 200 + 60


def test_delete_removes_the_branch_and_its_env_file(
    neon: FakeNeon, clock: FakeClock, root: Path
) -> None:
    """A delete finds the exact name, deletes it by id, and removes the file."""
    _serve_branch_list(
        neon,
        {"id": "br-longer", "name": f"{NAME}9"},
        {"id": BRANCH_ID, "name": NAME},
    )
    neon.answer(
        "DELETE",
        DELETE_PATH,
        (
            200,
            {
                "branch": {"id": BRANCH_ID},
                "operations": [_operation("op-delete-1", "delete_timeline", "running")],
            },
        ),
    )
    (root / f"{NAME}.env").write_text("DATABASE_URL='x'\n")

    assert _call("branch_delete", {"name": NAME}) == _success(name=NAME, deleted=True)
    assert neon.seen == CLEANUP_REQUESTS
    assert clock.sleeps == []
    assert list(root.iterdir()) == []


@pytest.mark.parametrize(
    "name",
    [
        "run-20261130t101500z-a1b2c3",
        "e2e-run",
        "e2e-run-20261130t101500z-a1b2c",
        "e2e-run-20261130t101500z-a1b2c3d",
        "e2e-run-20261130T101500Z-a1b2c3",
        "e2e-run-20261130t101500z-A1B2C3",
        "e2e-run-x-20261130t101500z-a1b2c3",
        "e2e-runx20261130t101500z-a1b2c3",
        f"{NAME}\n",
        f"../{NAME}",
        "br-new-branch-1",
    ],
)
def test_delete_refuses_a_name_outside_the_prefix_before_any_request(
    neon: FakeNeon, root: Path, name: str
) -> None:
    """Only a name of the plugin's form under the grant's prefix is accepted."""
    assert _call("branch_delete", {"name": name}) == _refusal(
        f"{name!r} is not a branch name under prefix 'e2e-run'"
    )
    assert neon.seen == []


def test_delete_of_a_branch_already_gone_still_removes_its_file(
    neon: FakeNeon, root: Path
) -> None:
    """No branch with the name is deleted false, and the file still goes."""
    _serve_branch_list(neon, {"id": "br-longer", "name": f"{NAME}9"})
    (root / f"{NAME}.env").write_text("DATABASE_URL='x'\n")

    assert _call("branch_delete", {"name": NAME}) == _success(name=NAME, deleted=False)
    assert neon.seen == [("GET", SEARCH_PATH)]
    assert list(root.iterdir()) == []


def test_delete_answered_404_is_deleted_false(neon: FakeNeon, root: Path) -> None:
    """A branch that vanished between the list and the delete is already gone."""
    _serve_branch_list(neon, {"id": BRANCH_ID, "name": NAME})

    assert _call("branch_delete", {"name": NAME}) == _success(name=NAME, deleted=False)
    assert neon.seen == CLEANUP_REQUESTS


def test_delete_of_two_branches_with_the_name_fails_and_deletes_neither(
    neon: FakeNeon, root: Path
) -> None:
    """More than one exact match fails the call before any delete."""
    _serve_branch_list(
        neon, {"id": BRANCH_ID, "name": NAME}, {"id": "br-twin", "name": NAME}
    )
    (root / f"{NAME}.env").write_text("DATABASE_URL='x'\n")

    assert _call("branch_delete", {"name": NAME}) == _failure(
        f"2 branches are named {NAME!r}"
    )
    assert neon.seen == [("GET", SEARCH_PATH)]
    assert (root / f"{NAME}.env").exists()


@pytest.mark.parametrize("answer", [{}, {"branches": {"id": BRANCH_ID}}])
def test_delete_of_a_list_with_no_branches_fails(
    neon: FakeNeon, answer: dict[str, object]
) -> None:
    """A list answer without a branches list fails the call."""
    neon.answer("GET", SEARCH_PATH, (200, answer))

    assert _call("branch_delete", {"name": NAME}) == _failure(
        f"GET {BRANCHES} answered branches that are not a list"
    )


def test_delete_retries_a_busy_branch_until_90_seconds(
    neon: FakeNeon, clock: FakeClock
) -> None:
    """A branch locked by another operation is retried until the deadline."""
    _serve_branch_list(neon, {"id": BRANCH_ID, "name": NAME})
    neon.answer("DELETE", DELETE_PATH, (423, b"locked"))

    assert _call("branch_delete", {"name": NAME}) == _failure(
        f"DELETE {DELETE_PATH} answered 423: locked"
    )
    assert START + 80 < clock.now < START + 90


def test_delete_whose_file_cannot_be_removed_fails(neon: FakeNeon, root: Path) -> None:
    """An env file path that cannot be unlinked is a failure, after the delete."""
    _serve_branch_list(neon)
    (root / f"{NAME}.env").mkdir()

    result = _call("branch_delete", {"name": NAME})

    assert result["exit_code"] == 1
    assert f"{NAME}.env" in str(result["stderr"])


def test_delete_refuses_without_the_grant_settings(
    neon: FakeNeon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A grant env with no root is a refusal, and nothing is sent."""
    monkeypatch.delenv("AGENT_PROXY_ROOTS")

    assert _call("branch_delete", {"name": NAME}) == _refusal(
        "the grant must give exactly one root: AGENT_PROXY_ROOTS is not set"
    )
    assert neon.seen == []


def test_the_name_rule_accepts_the_names_create_builds() -> None:
    """A name branch_name builds is a name under its prefix."""
    name = actions.branch_name("run", NOW)

    assert name.startswith("run-20261130t101500z-")
    assert actions.is_branch_name(name, "run")

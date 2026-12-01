import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import pytest
from fake_transport import EXPIRES_AT, ISSUED, TOKEN, Answer, FakeTransport
from github_app_plugin import app_jwt, entry
from keys import GeneratedKey

ENTRY = Path(__file__).parents[2] / "scripts" / "entry"
APP_ID = "12345"
INSTALLATION_ID = "42"
URL = "https://api.github.com/app/installations/42/access_tokens"
PATH = "/app/installations/42/access_tokens"
PREFIX = "github-app plugin failed: "


@pytest.fixture
def inputs(monkeypatch: pytest.MonkeyPatch, pkcs1_key: GeneratedKey) -> GeneratedKey:
    """Set both IDs, and point the key path at the PKCS#1 test key."""
    monkeypatch.setenv("GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("GITHUB_INSTALLATION_ID", INSTALLATION_ID)
    for name in ("GITHUB_TOKEN_REPOSITORIES", "GITHUB_TOKEN_PERMISSIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(app_jwt, "KEY_PATH", str(pkcs1_key.private))
    return pkcs1_key


def _run(capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    exit_code = entry.main()
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def _claims(authorization: str) -> dict[str, object]:
    claims = authorization.removeprefix("Bearer ").split(".")[1]
    return json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))


def test_a_201_prints_the_value_and_expiry_as_one_compact_line(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The token and GitHub's expires_at print as one JSON line, with exit 0."""
    assert _run(capsys) == (
        0,
        f'{{"value":"{TOKEN}","expires_at":"{EXPIRES_AT}"}}\n',
        "",
    )


def test_the_request_names_the_installation_and_the_app(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The POST goes to the installation's URL with a JWT issued by the App."""
    _run(capsys)

    [request] = transport.seen
    assert request.full_url == URL
    assert _claims(transport.authorization())["iss"] == APP_ID


@pytest.mark.parametrize("name", ["GITHUB_APP_ID", "GITHUB_INSTALLATION_ID"])
@pytest.mark.parametrize("unset", [None, ""])
def test_an_unset_id_fails_before_any_request(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    unset: str | None,
) -> None:
    """An absent or empty ID exits 1 with one line, and sends nothing."""
    if unset is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, unset)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}{name} is not set; the provided credential's env sets it\n",
    )
    assert transport.seen == []


@pytest.mark.parametrize("name", ["GITHUB_APP_ID", "GITHUB_INSTALLATION_ID"])
@pytest.mark.parametrize("value", ["12a", " 12", "12\n", "-1", "١٢"])
def test_an_id_that_is_not_digits_fails_before_any_request(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    """An ID holding anything but ASCII digits exits 1 with one line."""
    monkeypatch.setenv(name, value)

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}{name} is not a string of digits: {value!r}\n",
    )
    assert transport.seen == []


REPOSITORIES = "GITHUB_TOKEN_REPOSITORIES"
PERMISSIONS = "GITHUB_TOKEN_PERMISSIONS"


def _body(transport: FakeTransport) -> dict[str, object]:
    [request] = transport.seen
    assert request.data is not None
    return json.loads(request.data)


def test_no_narrowing_variable_sends_an_empty_body(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With neither variable set, the POST has no body and no content type."""
    _run(capsys)

    [request] = transport.seen
    assert request.data == b""
    assert "Content-type" not in request.headers


@pytest.mark.parametrize(
    ("name", "value", "body"),
    [
        (REPOSITORIES, "one,two", {"repositories": ["one", "two"]}),
        (
            REPOSITORIES,
            " one , two.x ,_y-z ",
            {"repositories": ["one", "two.x", "_y-z"]},
        ),
        (REPOSITORIES, "a" * 100, {"repositories": ["a" * 100]}),
        (REPOSITORIES, "...", {"repositories": ["..."]}),
        (
            PERMISSIONS,
            "contents:read, pull_requests:write,metadata:admin",
            {
                "permissions": {
                    "contents": "read",
                    "pull_requests": "write",
                    "metadata": "admin",
                }
            },
        ),
    ],
)
def test_one_narrowing_variable_alone_becomes_its_body_member(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    body: dict[str, object],
) -> None:
    """Each variable puts its parsed items in the body, and nothing else."""
    monkeypatch.setenv(name, value)

    assert _run(capsys)[0] == 0
    assert _body(transport) == body


def test_both_narrowing_variables_make_one_body(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With both variables set, the body holds both members."""
    monkeypatch.setenv(REPOSITORIES, "one,two")
    monkeypatch.setenv(PERMISSIONS, "contents:read")

    assert _run(capsys)[0] == 0
    assert _body(transport) == {
        "repositories": ["one", "two"],
        "permissions": {"contents": "read"},
    }
    [request] = transport.seen
    assert request.headers["Content-type"] == "application/json"


def test_five_hundred_repository_names_are_accepted(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is 500 names, so 500 pass."""
    names = [f"repo{number}" for number in range(500)]
    monkeypatch.setenv(REPOSITORIES, ",".join(names))

    assert _run(capsys)[0] == 0
    assert _body(transport) == {"repositories": names}


REFUSED_NARROWINGS = [
    pytest.param(
        REPOSITORIES,
        "",
        f"{REPOSITORIES} is set but empty; unset it for no narrowing",
        id="repositories-empty",
    ),
    pytest.param(
        PERMISSIONS,
        "",
        f"{PERMISSIONS} is set but empty; unset it for no narrowing",
        id="permissions-empty",
    ),
    pytest.param(
        REPOSITORIES,
        "  ",
        f"{REPOSITORIES} is set but empty; unset it for no narrowing",
        id="repositories-blank",
    ),
    pytest.param(
        REPOSITORIES,
        "one,,two",
        f"{REPOSITORIES} holds an empty item: 'one,,two'",
        id="repositories-empty-item",
    ),
    pytest.param(
        REPOSITORIES,
        "one,",
        f"{REPOSITORIES} holds an empty item: 'one,'",
        id="repositories-trailing-comma",
    ),
    pytest.param(
        PERMISSIONS,
        "contents:read, ,issues:read",
        f"{PERMISSIONS} holds an empty item: 'contents:read, ,issues:read'",
        id="permissions-empty-item",
    ),
    *(
        pytest.param(
            REPOSITORIES,
            f"good,{item}",
            f"{REPOSITORIES} item {item!r} is not a repository name: "
            "use 1 to 100 of A-Z a-z 0-9 . _ - and not . or ..",
            id=f"repositories-bad-name-{item[:10]!r}",
        )
        for item in [".", "..", "a/b", "owner/repo", "a b", "a" * 101, "é", "a\nb"]
    ),
    pytest.param(
        REPOSITORIES,
        "one,two,one",
        f"{REPOSITORIES} repeats 'one'",
        id="repositories-repeat",
    ),
    pytest.param(
        REPOSITORIES,
        ",".join(f"r{number}" for number in range(501)),
        f"{REPOSITORIES} holds 501 names; GitHub allows at most 500",
        id="repositories-too-many",
    ),
    *(
        pytest.param(
            PERMISSIONS,
            item,
            f"{PERMISSIONS} item {item!r} is not name:level",
            id=f"permissions-bad-pair-{item!r}",
        )
        for item in ["contents", "contents:read:write", "contents=read"]
    ),
    *(
        pytest.param(
            PERMISSIONS,
            item,
            f"{PERMISSIONS} item {item!r} has a permission name outside [a-z_]+",
            id=f"permissions-bad-name-{item!r}",
        )
        for item in [":read", "Contents:read", "pull-requests:read", "a1:read"]
    ),
    *(
        pytest.param(
            PERMISSIONS,
            item,
            f"{PERMISSIONS} item {item!r} has a level other than read, write, or admin",
            id=f"permissions-bad-level-{item!r}",
        )
        for item in ["contents:", "contents:Read", "contents:owner", "contents:ro"]
    ),
    pytest.param(
        PERMISSIONS,
        "contents:read,issues:write,contents:write",
        f"{PERMISSIONS} repeats the permission 'contents'",
        id="permissions-repeat",
    ),
]


@pytest.mark.parametrize(("name", "value", "reason"), REFUSED_NARROWINGS)
def test_a_bad_narrowing_variable_fails_before_the_key_is_read(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    name: str,
    value: str,
    reason: str,
) -> None:
    """A refused value exits 1 with one line naming it, and sends nothing."""
    monkeypatch.setattr(app_jwt, "KEY_PATH", str(tmp_path / "absent"))
    monkeypatch.setenv(name, value)

    assert _run(capsys) == (1, "", f"{PREFIX}{reason}\n")
    assert transport.seen == []


def test_githubs_refusal_of_a_narrowing_reaches_the_failure_line(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub's 422 for a permission the App lacks prints through the answer path."""
    monkeypatch.setenv(PERMISSIONS, "secrets:write")
    message = "The permissions requested are not granted to this installation."
    transport.answer = (422, {}, json.dumps({"message": message}).encode())

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}POST {PATH} answered 422: {message}\n",
    )


def test_an_unreadable_key_fails_before_any_request(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A key that cannot be opened exits 1 with one line naming its path."""
    absent = tmp_path / "github-app-key"
    monkeypatch.setattr(app_jwt, "KEY_PATH", str(absent))

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}the App key at {absent} cannot be read: No such file or directory\n",
    )
    assert transport.seen == []


def test_a_refusal_prints_its_status_and_githubs_message(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 401 from GitHub exits 1 with one line holding its status and message."""
    transport.answer = (401, {}, b'{"message": "Bad credentials"}')

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}POST {PATH} answered 401: Bad credentials\n",
    )


def test_an_unreachable_host_prints_the_error(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A request with no answer exits 1 with one line holding the error."""
    transport.failure = urllib.error.URLError("Tunnel connection failed: 403")

    assert _run(capsys) == (
        1,
        "",
        f"{PREFIX}POST {PATH} failed: <urlopen error Tunnel connection failed: 403>\n",
    )


def _echo_authorization(request: urllib.request.Request) -> Answer:
    authorization = request.headers["Authorization"]
    return 401, {}, json.dumps({"message": f"Authorization: {authorization}"}).encode()


@pytest.mark.parametrize(
    "answer",
    [
        _echo_authorization,
        (201, {}, json.dumps({"token": TOKEN}).encode()),
        (200, {}, ISSUED),
        (500, {}, ISSUED),
    ],
)
def test_no_failure_line_holds_the_key_the_jwt_or_a_token(
    inputs: GeneratedKey,
    transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    answer: Answer | Callable[[urllib.request.Request], Answer],
) -> None:
    """Whatever the answer holds, the one stderr line never quotes a secret."""
    transport.answer = answer

    exit_code, out, err = _run(capsys)

    key_lines = inputs.private.read_text().splitlines()[1:-1]
    secrets = [transport.authorization().removeprefix("Bearer "), TOKEN, *key_lines]
    assert (exit_code, out, err.count("\n"), err.endswith("\n")) == (1, "", 1, True)
    assert [secret for secret in secrets if secret in err] == []


def test_the_entry_script_runs_main_as_a_program(pkcs1_key: GeneratedKey) -> None:
    """The image's executable prints main's one failure line and exits with it."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"GITHUB_APP_ID", "GITHUB_INSTALLATION_ID"}
    }

    completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [sys.executable, str(ENTRY)],
        capture_output=True,
        check=False,
        env=environment,
        input="{}",
        text=True,
    )

    assert (completed.returncode, completed.stdout, completed.stderr) == (
        1,
        "",
        f"{PREFIX}GITHUB_APP_ID is not set; the provided credential's env sets it\n",
    )

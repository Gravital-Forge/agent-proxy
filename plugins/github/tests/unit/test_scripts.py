import json
import os
import re
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from github_plugin import attachments, scripts

STUB_DIR = Path(__file__).parents[1] / "stub"
TOKEN = "unit-token"
SHA = "0123456789abcdef0123456789abcdef01234567"
DEFAULT_FIELDS = "number,title,url,headRefName,state,statusCheckRollup"
CHECKS_7 = (
    "build\tfail\t1m\thttps://github.com/o/n/actions/runs/101/job/1\t\n"
    "lint\tpass\t10s\thttps://github.com/o/n/actions/runs/102/job/2\t\n"
    "test\tfail\t2m\thttps://github.com/o/n/actions/runs/101/job/3\t\n"
)
FAILED_LINE = "build\tfail\t1m\thttps://github.com/o/n/actions/runs/101/job/1\t"
JOB_LOGS_PATH = "/repos/o/n/actions/jobs/{job_id}/logs"
LOG_URL = "https://results-receiver.invalid/job/{job_id}?sig=s"
NOT_FOUND = b'{"message":"Not Found"}'
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
PR_HEAD_JQ = (
    "{state, head_ref: .head.ref, head_sha: .head.sha, "
    "head_repo: .head.repo.full_name, base_repo: .base.repo.full_name}"
)
UNLISTED_REFUSAL = {
    "exit_code": 2,
    "stdout": "",
    "stderr": "github plugin refused: repository 'o/n' is not in GITHUB_REPOS\n",
}
# One input on the repository o/n for each script action.
SCRIPT_INPUTS: dict[str, dict[str, object]] = {
    "pr_create": {
        "repo": "o/n",
        "base": "main",
        "head": "task/x",
        "title": "t",
        "body": "b",
    },
    "pr_edit": {"repo": "o/n", "pr_number": 3, "title": "t"},
    "pr_view": {"repo": "o/n", "pr": "3"},
    "pr_fetch": {"repo": "o/n", "pr_number": 5},
    "pr_reply": {"repo": "o/n", "pr_number": 3, "body": "hi"},
    "pr_checks": {"repo": "o/n", "pr_number": 3},
    "pr_close": {"repo": "o/n", "pr_number": 3},
    "job_log_url": {"repo": "o/n", "job_id": 1},
    "tag_list": {"repo": "o/n", "prefix": "v"},
    "tag_create": {"repo": "o/n", "tag": "v0.6.1", "sha": SHA},
    "run_rerun": {"repo": "o/n", "run_id": 11},
    "pr_merge": {"repo": "o/n", "pr_number": 31, "head_sha": SHA},
    "image_upload": {"repo": "o/n", "images": [{"path": "/r/x.png"}]},
}
# The members a refusal of each action holds beside the three of every result.
REFUSAL_EXTRAS: dict[str, dict[str, object]] = {"image_upload": {"images": []}}
# image_upload needs a root and a user's token, so its own tests run it.
GH_SCRIPT_ACTIONS = sorted(set(SCRIPT_INPUTS) - {"job_log_url", "image_upload"})


@dataclass
class FakeApi:
    """A plain-HTTP API: its answers by path, and each request it saw."""

    answers: dict[str, tuple[int, dict[str, str], bytes]] = field(default_factory=dict)
    seen: list[tuple[str, Message]] = field(default_factory=list)

    def redirect(self, job_id: int) -> str:
        """Answer job_id's log request with a 302 to its log URL; return the URL."""
        url = LOG_URL.format(job_id=job_id)
        path = JOB_LOGS_PATH.format(job_id=job_id)
        self.answers[path] = (302, {"Location": url}, b"")
        return url


@pytest.fixture(autouse=True)
def gh_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the stub gh first on PATH, list o/n, and return the file gh logs to.

    The grant's GITHUB_RERUN_EVENTS lists pull_request, its
    GITHUB_MERGE_HEAD_PREFIXES lists release/, and its GITHUB_MERGE_METHOD is
    squash.
    """
    log = tmp_path / "gh.log"
    monkeypatch.setenv("PATH", f"{STUB_DIR}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_STUB_LOG", str(log))
    monkeypatch.setenv("GH_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_REPOS", "o/n")
    monkeypatch.setenv("GITHUB_RERUN_EVENTS", "pull_request")
    monkeypatch.setenv("GITHUB_MERGE_HEAD_PREFIXES", "release/")
    monkeypatch.setenv("GITHUB_MERGE_METHOD", "squash")
    return log


@pytest.fixture
def attach_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make tmp_path/root the one root, holding three files to attach."""
    root = tmp_path / "root"
    root.mkdir()
    for name in ("demo.png", "demo.mp4", "upload-fails.png"):
        (root / name).write_bytes(b"x")
    monkeypatch.setenv("AGENT_PROXY_ROOTS", json.dumps([str(root)]))
    monkeypatch.delenv("GITHUB_PR_ATTACHMENTS", raising=False)
    monkeypatch.setattr(attachments, "TREE_PARENT", str(tmp_path))
    return root


@pytest.fixture
def direct(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the proxy variables, so urllib connects straight to API_URL."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch, direct: None) -> Iterator[FakeApi]:
    """Serve a FakeApi on 127.0.0.1, and point scripts.API_URL at it."""
    fake = FakeApi()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            """Record the request, then send the answer for its path, or 404."""
            fake.seen.append((self.path, self.headers))
            status, headers, body = fake.answers.get(self.path, (404, {}, NOT_FOUND))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            """Log nothing, so the test output stays clean."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(scripts, "API_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@dataclass
class RawApi:
    """A socket that answers every request with the same bytes, then closes."""

    answer: bytes = b""


def _read_request(connection: socket.socket) -> None:
    """Read a request up to the blank line that ends its headers."""
    request = b""
    while b"\r\n\r\n" not in request:
        chunk = connection.recv(65536)
        if not chunk:
            return
        request += chunk


@pytest.fixture
def raw_api(monkeypatch: pytest.MonkeyPatch, direct: None) -> Iterator[RawApi]:
    """Serve a RawApi on 127.0.0.1, and point scripts.API_URL at it."""
    raw = RawApi()
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.1)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            with connection:
                _read_request(connection)
                connection.sendall(raw.answer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    port = listener.getsockname()[1]
    monkeypatch.setattr(scripts, "API_URL", f"http://127.0.0.1:{port}")
    try:
        yield raw
    finally:
        stop.set()
        thread.join()
        listener.close()


def _calls(log: Path) -> list[list[str]]:
    """Return each argv the stub gh logged, in the order it ran."""
    return [json.loads(line) for line in log.read_text().splitlines()]


def _normalized_item(argument: str) -> str:
    """Return argument, with the path of an --attach= item normalized."""
    if not argument.startswith("--attach="):
        return argument
    path, hash_mark, alt = argument.removeprefix("--attach=").partition("#")
    return f"--attach={os.path.normpath(path)}{hash_mark}{alt}"


def _normalized_calls(log: Path) -> list[list[str]]:
    """Return each argv the stub gh logged, with --attach= paths normalized."""
    return [[_normalized_item(argument) for argument in call] for call in _calls(log)]


def _echo(*argv: str) -> scripts.ScriptResult:
    """Return the result of a call the stub gh has no canned answer for."""
    echo = json.dumps({"argv": list(argv), "gh_token": TOKEN}, separators=(",", ":"))
    return {"exit_code": 0, "stdout": f"{echo}\n", "stderr": ""}


def test_actions_holds_each_script_action() -> None:
    """The table names every script action this plugin runs."""
    assert set(scripts.ACTIONS) == {
        "pr_create",
        "pr_edit",
        "pr_view",
        "pr_fetch",
        "pr_reply",
        "pr_checks",
        "pr_close",
        "job_log_url",
        "tag_list",
        "tag_create",
        "run_rerun",
        "pr_merge",
        "image_upload",
    }


def test_run_gh_returns_ghs_exit_code_and_streams() -> None:
    """run_gh returns gh's exit code, stdout, and stderr."""
    result = scripts.run_gh(["pr", "checks", "8", "--repo", "o/n"])

    assert result == {"exit_code": 1, "stdout": "", "stderr": "no checks reported\n"}


def test_run_gh_runs_gh_in_the_process_environment() -> None:
    """The stub gh sees GH_TOKEN from the process environment."""
    result = scripts.run_gh(["auth", "status"])

    assert result == _echo("auth", "status")


def test_pr_create_passes_each_text_as_one_flag_item() -> None:
    """Each text is one --flag=value item, so a leading '-' stays a value."""
    result = scripts.pr_create(
        {
            "repo": "o/n",
            "base": "main",
            "head": "task/x",
            "title": "-t",
            "body": "- one\n- two",
        }
    )

    assert result == _echo(
        "pr",
        "create",
        "--repo",
        "o/n",
        "--base=main",
        "--head=task/x",
        "--title=-t",
        "--body=- one\n- two",
    )


def test_pr_edit_passes_each_field_given() -> None:
    """Title, body, and base each become a --flag=value item after the number."""
    result = scripts.pr_edit(
        {"repo": "o/n", "pr_number": 5, "title": "t", "body": "b", "base": "main"}
    )

    assert result == _echo(
        "pr", "edit", "5", "--repo", "o/n", "--title=t", "--body=b", "--base=main"
    )


def test_pr_edit_leaves_out_each_field_absent() -> None:
    """A field absent from the input adds nothing to the argv."""
    result = scripts.pr_edit({"repo": "o/n", "pr_number": 5, "title": "t"})

    assert result == _echo("pr", "edit", "5", "--repo", "o/n", "--title=t")


def test_pr_edit_passes_an_empty_field_through() -> None:
    """An empty body is still passed, so gh clears the body."""
    result = scripts.pr_edit({"repo": "o/n", "pr_number": 5, "body": ""})

    assert result == _echo("pr", "edit", "5", "--repo", "o/n", "--body=")


def test_a_number_is_written_as_decimal_digits() -> None:
    """A whole float, which the schema accepts as an integer, becomes digits."""
    result = scripts.pr_edit({"repo": "o/n", "pr_number": 5.0, "title": "t"})

    assert result == _echo("pr", "edit", "5", "--repo", "o/n", "--title=t")


def test_pr_create_passes_each_attachment_after_the_other_flags(
    attach_root: Path, gh_log: Path
) -> None:
    """Each attach entry is one --attach= item, in order, after every other flag."""
    png, mp4 = attach_root / "demo.png", attach_root / "demo.mp4"
    arguments = {
        **SCRIPT_INPUTS["pr_create"],
        "attach": [{"path": str(png)}, {"path": str(mp4)}],
    }

    scripts.pr_create(arguments)

    assert _normalized_calls(gh_log) == [
        [
            "pr",
            "create",
            "--repo",
            "o/n",
            "--base=main",
            "--head=task/x",
            "--title=t",
            "--body=b",
            f"--attach={png}",
            f"--attach={mp4}",
        ]
    ]


def test_pr_create_passes_an_attachments_alt_after_a_hash(
    attach_root: Path, gh_log: Path
) -> None:
    """An entry's alt follows its path after a '#', in the one --attach= item."""
    png = attach_root / "demo.png"
    arguments = {
        **SCRIPT_INPUTS["pr_create"],
        "attach": [{"path": str(png), "alt": "The demo"}],
    }

    scripts.pr_create(arguments)

    assert _normalized_calls(gh_log)[0][-1] == f"--attach={png}#The demo"


def test_pr_edit_passes_each_attachment_after_the_other_flags(
    attach_root: Path, gh_log: Path
) -> None:
    """The --attach= items follow the number, --repo, and each field given."""
    png, mp4 = attach_root / "demo.png", attach_root / "demo.mp4"

    scripts.pr_edit(
        {
            "repo": "o/n",
            "pr_number": 5,
            "body": "b",
            "attach": [{"path": str(png)}, {"path": str(mp4)}],
        }
    )

    assert _normalized_calls(gh_log) == [
        [
            "pr",
            "edit",
            "5",
            "--repo",
            "o/n",
            "--body=b",
            f"--attach={png}",
            f"--attach={mp4}",
        ]
    ]


def test_pr_edit_with_attach_alone_passes_no_other_field(
    attach_root: Path, gh_log: Path
) -> None:
    """An edit whose only change is attach passes no body, title, or base."""
    png = attach_root / "demo.png"

    scripts.pr_edit({"repo": "o/n", "pr_number": 5, "attach": [{"path": str(png)}]})

    assert _normalized_calls(gh_log) == [
        ["pr", "edit", "5", "--repo", "o/n", f"--attach={png}"]
    ]


@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
def test_gh_gets_a_private_path_and_the_result_names_the_entrys_path(
    attach_root: Path, gh_log: Path, name: str
) -> None:
    """The argv holds the private path, and the stub's echo of it comes back undone."""
    png = attach_root / "demo.png"
    arguments = {**SCRIPT_INPUTS[name], "attach": [{"path": str(png)}]}

    result = scripts.ACTIONS[name](arguments)

    assert _calls(gh_log)[0][-1] != f"--attach={png}"
    assert f"--attach={png}" in result["stdout"]
    assert _calls(gh_log)[0][-1] not in result["stdout"]


@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
def test_a_failed_uploads_stderr_holds_no_private_path(
    attach_root: Path, gh_log: Path, name: str
) -> None:
    """The message about a failed upload names the entry's path alone."""
    fails = attach_root / "upload-fails.png"
    arguments = {**SCRIPT_INPUTS[name], "attach": [{"path": str(fails)}]}

    result = scripts.ACTIONS[name](arguments)

    private = _calls(gh_log)[0][-1].removeprefix("--attach=")
    assert private not in result["stderr"]
    assert f"could not upload {fails}:" in result["stderr"]


def test_a_refused_attach_entry_never_runs_gh(attach_root: Path, gh_log: Path) -> None:
    """A path that fails its check is the refusal, and gh never runs."""
    missing = str(attach_root / "missing.png")
    arguments = {**SCRIPT_INPUTS["pr_create"], "attach": [{"path": missing}]}

    result = scripts.run_script("pr_create", json.dumps(arguments).encode())

    assert result == {
        "exit_code": 2,
        "stdout": "",
        "stderr": "github plugin refused: "
        f"attach path '{missing}' is not a regular file\n",
    }
    assert not gh_log.exists()


@pytest.mark.parametrize("setting", ["off", "yes"])
@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
def test_a_call_without_attach_runs_under_any_setting(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path, name: str, setting: str
) -> None:
    """GITHUB_PR_ATTACHMENTS governs attach alone, so a call without it runs."""
    monkeypatch.setenv("GITHUB_PR_ATTACHMENTS", setting)

    result = scripts.run_script(name, json.dumps(SCRIPT_INPUTS[name]).encode())

    assert result["exit_code"] == 0
    assert len(_calls(gh_log)) == 1


def test_run_script_refuses_attach_with_the_setting_off_before_gh_runs(
    monkeypatch: pytest.MonkeyPatch, attach_root: Path, gh_log: Path
) -> None:
    """With the setting off, a call with attach is the refusal, and gh never runs."""
    monkeypatch.setenv("GITHUB_PR_ATTACHMENTS", "off")
    arguments = {
        **SCRIPT_INPUTS["pr_create"],
        "attach": [{"path": str(attach_root / "demo.png")}],
    }

    result = scripts.run_script("pr_create", json.dumps(arguments).encode())

    assert result == {
        "exit_code": 2,
        "stdout": "",
        "stderr": "github plugin refused: "
        "attach is off: GITHUB_PR_ATTACHMENTS is 'off'\n",
    }
    assert not gh_log.exists()


def test_pr_edit_adds_the_pull_request_its_last_stdout_line_names() -> None:
    """A last non-empty stdout line that is a pull request URL adds URL and number."""
    result = scripts.pr_edit({"repo": "o/n", "pr_number": 5, "title": "opened"})

    assert result == {
        "exit_code": 0,
        "stdout": "https://github.com/o/n/pull/5\n\n",
        "stderr": "",
        "pr_url": "https://github.com/o/n/pull/5",
        "pr_number": 5,
    }


@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
def test_a_failed_upload_still_returns_the_pull_request(
    attach_root: Path, name: str
) -> None:
    """A failed upload's exit 1 still carries the pull request's URL and number."""
    fails = attach_root / "upload-fails.png"
    entries = [
        {"path": str(attach_root / "demo.png")},
        {"path": str(fails)},
        {"path": str(attach_root / "demo.mp4")},
    ]

    result = scripts.ACTIONS[name]({**SCRIPT_INPUTS[name], "attach": entries})

    assert result == {
        "exit_code": 1,
        "stdout": "https://github.com/o/n/pull/5\n",
        "stderr": f"could not upload {fails}: rate limited; wait and try again\n",
        "pr_url": "https://github.com/o/n/pull/5",
        "pr_number": 5,
    }


@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
def test_a_stdout_without_a_pull_request_url_adds_neither(name: str) -> None:
    """A stdout with no pull request URL last adds no pr_url or pr_number."""
    result = scripts.ACTIONS[name](SCRIPT_INPUTS[name])

    assert ("pr_url" in result, "pr_number" in result) == (False, False)


def test_pr_view_asks_for_the_fields_given() -> None:
    """The fields input becomes the --json value."""
    result = scripts.pr_view({"repo": "o/n", "pr": "7", "fields": "number,url"})

    assert result == _echo("pr", "view", "7", "--repo", "o/n", "--json=number,url")


def test_pr_view_asks_for_the_default_fields_without_fields() -> None:
    """With no fields input, gh is asked for the default field list."""
    result = scripts.pr_view({"repo": "o/n", "pr": "7"})

    assert result == _echo(
        "pr", "view", "7", "--repo", "o/n", f"--json={DEFAULT_FIELDS}"
    )


def test_pr_view_asks_for_the_default_fields_on_empty_fields() -> None:
    """An empty fields input asks for the default field list too."""
    result = scripts.pr_view({"repo": "o/n", "pr": "7", "fields": ""})

    assert result == _echo(
        "pr", "view", "7", "--repo", "o/n", f"--json={DEFAULT_FIELDS}"
    )


def test_pr_fetch_returns_the_three_lists_as_one_object(gh_log: Path) -> None:
    """The three GETs run in order, and stdout holds their lists by name."""
    result = scripts.pr_fetch({"repo": "o/n", "pr_number": 5})

    assert result == {
        "exit_code": 0,
        "stdout": '{"inline_comments":[{"id":1}],"reviews":[{"id":2}],'
        '"conversation":[{"id":3}]}',
        "stderr": "",
    }
    assert _calls(gh_log) == [
        ["api", "repos/o/n/pulls/5/comments"],
        ["api", "repos/o/n/pulls/5/reviews"],
        ["api", "repos/o/n/issues/5/comments"],
    ]


def test_pr_fetch_stops_at_the_first_failed_get(gh_log: Path) -> None:
    """A failed second GET is the result, and the third never runs."""
    result = scripts.pr_fetch({"repo": "o/n", "pr_number": 6})

    assert result == {"exit_code": 1, "stdout": "", "stderr": "HTTP 404: Not Found\n"}
    assert _calls(gh_log) == [
        ["api", "repos/o/n/pulls/6/comments"],
        ["api", "repos/o/n/pulls/6/reviews"],
    ]


def test_pr_fetch_refuses_a_get_that_prints_no_json() -> None:
    """A GET that exits 0 with stdout that is not JSON is refused, naming its path."""
    with pytest.raises(scripts.RefusalError, match="repos/o/n/pulls/9/comments"):
        scripts.pr_fetch({"repo": "o/n", "pr_number": 9})


def test_pr_reply_answers_the_comment_given() -> None:
    """With comment_id, the body is posted as a reply to that inline comment."""
    result = scripts.pr_reply(
        {"repo": "o/n", "pr_number": 5, "body": "- yes", "comment_id": 42}
    )

    assert result == _echo(
        "api",
        "-X",
        "POST",
        "repos/o/n/pulls/5/comments/42/replies",
        "-f",
        "body=- yes",
    )


def test_pr_reply_comments_on_the_pull_request_without_comment_id() -> None:
    """Without comment_id, the body is posted to the pull request's conversation."""
    result = scripts.pr_reply({"repo": "o/n", "pr_number": 5, "body": "b"})

    assert result == _echo(
        "api", "-X", "POST", "repos/o/n/issues/5/comments", "-f", "body=b"
    )


def test_pr_checks_appends_each_failed_jobs_log_url(api: FakeApi, gh_log: Path) -> None:
    """Failed jobs 1 and 3 each get one URL line; passing job 2 gets none."""
    first = api.redirect(1)
    third = api.redirect(3)

    result = scripts.pr_checks({"repo": "o/n", "pr_number": 7})

    assert result == {
        "exit_code": 1,
        "stdout": f"{CHECKS_7}Failed job 1 log: {first}\nFailed job 3 log: {third}\n",
        "stderr": "",
    }
    assert _calls(gh_log) == [["pr", "checks", "7", "--repo", "o/n"]]
    assert [path for path, _ in api.seen] == [
        "/repos/o/n/actions/jobs/1/logs",
        "/repos/o/n/actions/jobs/3/logs",
    ]


def test_pr_checks_names_why_a_failed_jobs_log_url_is_unavailable(
    api: FakeApi,
) -> None:
    """A job whose log request fails gets an unavailable line with the reason."""
    first = api.redirect(1)

    result = scripts.pr_checks({"repo": "o/n", "pr_number": 7})

    assert result["stdout"] == (
        f"{CHECKS_7}Failed job 1 log: {first}\n"
        "Failed job 3 log unavailable: "
        f"GET /repos/o/n/actions/jobs/3/logs answered 404: {NOT_FOUND.decode()}\n"
    )


def test_pr_checks_ends_checks_without_a_newline_before_the_url_lines(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checks output with no final newline gains one before the first URL line."""
    url = api.redirect(1)
    monkeypatch.setattr(
        scripts,
        "run_gh",
        lambda _args: {"exit_code": 1, "stdout": FAILED_LINE, "stderr": "e\n"},
    )

    result = scripts.pr_checks({"repo": "o/n", "pr_number": 7})

    assert result == {
        "exit_code": 1,
        "stdout": f"{FAILED_LINE}\nFailed job 1 log: {url}\n",
        "stderr": "e\n",
    }


def test_pr_checks_names_a_job_failing_on_two_lines_once(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job named by two failing lines gets one URL line and one request."""
    url = api.redirect(1)
    checks = f"{FAILED_LINE}\n{FAILED_LINE}\n"
    monkeypatch.setattr(
        scripts,
        "run_gh",
        lambda _args: {"exit_code": 1, "stdout": checks, "stderr": ""},
    )

    result = scripts.pr_checks({"repo": "o/n", "pr_number": 7})

    assert result["stdout"] == f"{checks}Failed job 1 log: {url}\n"
    assert len(api.seen) == 1


def test_pr_checks_returns_a_failed_call_with_no_stdout(gh_log: Path) -> None:
    """A checks call failing with empty stdout is the result; no log is fetched."""
    result = scripts.pr_checks({"repo": "o/n", "pr_number": 8})

    assert result == {"exit_code": 1, "stdout": "", "stderr": "no checks reported\n"}
    assert _calls(gh_log) == [["pr", "checks", "8", "--repo", "o/n"]]


def test_pr_checks_returns_checks_with_no_failed_run_as_they_are() -> None:
    """Checks that name no failing run come back unchanged."""
    result = scripts.pr_checks({"repo": "o/n", "pr_number": 3})

    assert result == _echo("pr", "checks", "3", "--repo", "o/n")


def test_job_log_location_returns_the_redirects_location(api: FakeApi) -> None:
    """A 302's Location is returned; the request carries the token and API headers."""
    url = api.redirect(5)

    location = scripts.job_log_location("o/n", 5.0)

    assert location == url
    [(path, headers)] = api.seen
    assert path == "/repos/o/n/actions/jobs/5/logs"
    assert (
        headers["Authorization"],
        headers["Accept"],
        headers["X-GitHub-Api-Version"],
        headers["User-Agent"],
    ) == (
        f"Bearer {TOKEN}",
        "application/vnd.github+json",
        "2022-11-28",
        "agent-proxy-github-plugin",
    )


def test_job_log_location_names_the_status_and_body_of_a_404(api: FakeApi) -> None:
    """A job the API does not know fails with the answer's status and body."""
    with pytest.raises(scripts.LogUrlError) as raised:
        scripts.job_log_location("o/n", 2)

    assert str(raised.value) == (
        f"GET /repos/o/n/actions/jobs/2/logs answered 404: {NOT_FOUND.decode()}"
    )


def test_job_log_location_refuses_a_redirect_without_a_location(
    api: FakeApi,
) -> None:
    """A 302 with no Location header fails with its status and body."""
    api.answers[JOB_LOGS_PATH.format(job_id=1)] = (302, {}, b"moved")

    with pytest.raises(scripts.LogUrlError) as raised:
        scripts.job_log_location("o/n", 1)

    assert str(raised.value) == "GET /repos/o/n/actions/jobs/1/logs answered 302: moved"


def test_job_log_location_refuses_a_200_naming_200_characters_of_its_body(
    api: FakeApi,
) -> None:
    """A 200 is not a log URL; the reason holds the first 200 body characters."""
    api.answers[JOB_LOGS_PATH.format(job_id=1)] = (200, {}, b"x" * 300)

    with pytest.raises(scripts.LogUrlError) as raised:
        scripts.job_log_location("o/n", 1)

    assert str(raised.value) == (
        f"GET /repos/o/n/actions/jobs/1/logs answered 200: {'x' * 200}"
    )


@pytest.mark.usefixtures("direct")
def test_job_log_location_names_a_refused_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A port nothing listens on fails with the connection error."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(scripts, "API_URL", f"http://127.0.0.1:{port}")

    with pytest.raises(
        scripts.LogUrlError,
        match=r"^GET /repos/o/n/actions/jobs/1/logs failed: .*Connection refused",
    ):
        scripts.job_log_location("o/n", 1)


def test_job_log_location_names_an_answer_that_is_not_http(raw_api: RawApi) -> None:
    """An answer with no HTTP status line fails with the protocol error."""
    raw_api.answer = b"garbage\r\n\r\n"

    with pytest.raises(
        scripts.LogUrlError,
        match=r"^GET /repos/o/n/actions/jobs/1/logs failed: ",
    ):
        scripts.job_log_location("o/n", 1)


@pytest.mark.parametrize("status", ["200 OK", "404 Not Found"])
def test_job_log_location_names_a_body_shorter_than_its_length(
    raw_api: RawApi, status: str
) -> None:
    """A body cut short of its Content-Length fails with the protocol error."""
    raw_api.answer = f"HTTP/1.1 {status}\r\nContent-Length: 100\r\n\r\nshort".encode()

    with pytest.raises(
        scripts.LogUrlError,
        match=r"^GET /repos/o/n/actions/jobs/1/logs failed: IncompleteRead\(5 bytes",
    ):
        scripts.job_log_location("o/n", 1)


def test_pr_checks_names_a_protocol_failure_as_unavailable(raw_api: RawApi) -> None:
    """A protocol failure on a job's log request gives an unavailable line."""
    raw_api.answer = b"garbage\r\n\r\n"

    result = scripts.pr_checks({"repo": "o/n", "pr_number": 7})

    assert result["stdout"].startswith(
        f"{CHECKS_7}Failed job 1 log unavailable: "
        "GET /repos/o/n/actions/jobs/1/logs failed: "
    )


def test_job_log_location_refuses_without_gh_token(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GH_TOKEN unset is refused before any request."""
    monkeypatch.delenv("GH_TOKEN")

    with pytest.raises(scripts.RefusalError, match="^GH_TOKEN is not set$"):
        scripts.job_log_location("o/n", 1)

    assert api.seen == []


def test_job_log_location_refuses_an_empty_gh_token(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GH_TOKEN set to the empty string is refused before any request."""
    monkeypatch.setenv("GH_TOKEN", "")

    with pytest.raises(scripts.RefusalError, match="^GH_TOKEN is not set$"):
        scripts.job_log_location("o/n", 1)

    assert api.seen == []


@pytest.mark.parametrize("token", [" ", "\n", " \t\r\n"])
def test_job_log_location_refuses_a_gh_token_of_whitespace_alone(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """GH_TOKEN that strips to nothing is refused as unset, before any request."""
    monkeypatch.setenv("GH_TOKEN", token)

    with pytest.raises(scripts.RefusalError, match="^GH_TOKEN is not set$"):
        scripts.job_log_location("o/n", 1)

    assert api.seen == []


@pytest.mark.parametrize(
    "token",
    [f"{TOKEN}\n{TOKEN}", f"{TOKEN} x", f"{TOKEN}\x7f", f"{TOKEN}\x1b", f"{TOKEN}é"],
    ids=["inner-newline", "inner-space", "delete", "escape", "non-ascii"],
)
def test_job_log_location_refuses_a_gh_token_outside_visible_ascii(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    """A character that is not visible ASCII is refused before any request, unquoted."""
    monkeypatch.setenv("GH_TOKEN", token)

    with pytest.raises(scripts.RefusalError) as raised:
        scripts.job_log_location("o/n", 1)

    assert str(raised.value) == "GH_TOKEN holds a character that is not visible ASCII"
    assert api.seen == []


def test_job_log_url_sends_a_gh_token_without_its_trailing_newline(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GH_TOKEN with a trailing newline is sent stripped, and the call succeeds."""
    monkeypatch.setenv("GH_TOKEN", f"{TOKEN}\n")
    url = api.redirect(1)

    result = scripts.job_log_url({"repo": "o/n", "job_id": 1})

    [(_, headers)] = api.seen
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert result == {"exit_code": 0, "stdout": f"{url}\n", "stderr": ""}


def test_job_log_url_with_an_inner_newline_in_gh_token_returns_the_refusal(
    api: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GH_TOKEN with an inner newline is the refusal, and no stream holds the token."""
    monkeypatch.setenv("GH_TOKEN", f"{TOKEN}\n{TOKEN}")
    stdin = json.dumps({"repo": "o/n", "job_id": 1}).encode()

    result = scripts.run_script("job_log_url", stdin)

    assert result == {
        "exit_code": 2,
        "stdout": "",
        "stderr": "github plugin refused: "
        "GH_TOKEN holds a character that is not visible ASCII\n",
    }
    assert TOKEN not in result["stdout"] + result["stderr"]
    assert api.seen == []


def test_job_log_url_returns_the_url_as_its_stdout(api: FakeApi) -> None:
    """The job_log_url action prints the URL and a newline, and exits 0."""
    url = api.redirect(1)

    result = scripts.job_log_url({"repo": "o/n", "job_id": 1})

    assert result == {"exit_code": 0, "stdout": f"{url}\n", "stderr": ""}


def test_job_log_url_returns_the_reason_on_stderr(api: FakeApi) -> None:
    """A failed request is exit code 1 with the reason and a newline on stderr."""
    result = scripts.job_log_url({"repo": "o/n", "job_id": 2})

    assert result == {
        "exit_code": 1,
        "stdout": "",
        "stderr": (
            f"GET /repos/o/n/actions/jobs/2/logs answered 404: {NOT_FOUND.decode()}\n"
        ),
    }


def test_pr_close_passes_comment_and_delete_branch() -> None:
    """A comment becomes --comment=value, and delete_branch adds --delete-branch."""
    result = scripts.pr_close(
        {"repo": "o/n", "pr_number": 5, "comment": "-done", "delete_branch": True}
    )

    assert result == _echo(
        "pr", "close", "5", "--repo", "o/n", "--comment=-done", "--delete-branch"
    )


def test_pr_close_leaves_out_an_empty_comment_and_a_false_delete_branch() -> None:
    """An empty comment and a false delete_branch add nothing."""
    result = scripts.pr_close(
        {"repo": "o/n", "pr_number": 5, "comment": "", "delete_branch": False}
    )

    assert result == _echo("pr", "close", "5", "--repo", "o/n")


def test_pr_close_without_options_closes_only() -> None:
    """With neither option, gh only closes the pull request."""
    result = scripts.pr_close({"repo": "o/n", "pr_number": 5})

    assert result == _echo("pr", "close", "5", "--repo", "o/n")


def test_tag_list_paginates_the_refs_under_the_prefix_and_strips_their_namespace() -> (
    None
):
    """tag_list follows every page and prints each tag's bare name."""
    result = scripts.tag_list({"repo": "o/n", "prefix": "v"})

    assert result == _echo(
        "api",
        "--paginate",
        "--jq",
        '.[].ref | ltrimstr("refs/tags/")',
        "repos/o/n/git/matching-refs/tags/v",
    )


def test_tag_list_with_an_empty_prefix_matches_every_tag() -> None:
    """An empty prefix leaves the path ending at tags/."""
    result = scripts.tag_list({"repo": "o/n", "prefix": ""})

    assert result == _echo(
        "api",
        "--paginate",
        "--jq",
        '.[].ref | ltrimstr("refs/tags/")',
        "repos/o/n/git/matching-refs/tags/",
    )


def test_tag_create_posts_a_lightweight_tag_ref_at_the_commit() -> None:
    """tag_create posts refs/tags/<tag> and the sha, each as one -f item."""
    result = scripts.tag_create({"repo": "o/n", "tag": "v0.6.1", "sha": SHA})

    assert result == _echo(
        "api",
        "-X",
        "POST",
        "repos/o/n/git/refs",
        "-f",
        "ref=refs/tags/v0.6.1",
        "-f",
        f"sha={SHA}",
    )


def _read_of_run(run_id: int) -> list[str]:
    """Return the argv of the read of run run_id on o/n that run_rerun makes."""
    return ["api", "--jq", '.event // ""', f"repos/o/n/actions/runs/{run_id}"]


def _rerun(run_id: int, arguments: dict[str, object] | None = None) -> str:
    """Run run_script for run_rerun of run run_id, and return its stderr."""
    stdin = json.dumps({"repo": "o/n", "run_id": run_id, **(arguments or {})})
    return scripts.run_script("run_rerun", stdin.encode())["stderr"]


def test_run_rerun_of_a_listed_event_posts_to_the_rerun_endpoint(
    gh_log: Path,
) -> None:
    """The run's event is read, then the whole run is re-run, and gh's result is it."""
    result = scripts.run_rerun({"repo": "o/n", "run_id": 11})

    assert result == _echo("api", "-X", "POST", "repos/o/n/actions/runs/11/rerun")
    assert _calls(gh_log) == [
        _read_of_run(11),
        ["api", "-X", "POST", "repos/o/n/actions/runs/11/rerun"],
    ]


@pytest.mark.parametrize("failed_only", [False, True])
def test_run_rerun_posts_to_the_endpoint_failed_only_picks(
    gh_log: Path, failed_only: bool
) -> None:
    """A true failed_only posts to rerun-failed-jobs, and a false one to rerun."""
    endpoint = "rerun-failed-jobs" if failed_only else "rerun"
    path = f"repos/o/n/actions/runs/11/{endpoint}"

    result = scripts.run_rerun(
        {"repo": "o/n", "run_id": 11, "failed_only": failed_only}
    )

    assert result == _echo("api", "-X", "POST", path)
    assert _calls(gh_log)[1:] == [["api", "-X", "POST", path]]


def test_run_rerun_takes_the_run_id_as_decimal_digits(gh_log: Path) -> None:
    """A run_id of 11.0, which JSON Schema counts an integer, reads and posts as 11."""
    result = scripts.run_rerun({"repo": "o/n", "run_id": 11.0})

    assert result["exit_code"] == 0
    assert _calls(gh_log)[0] == _read_of_run(11)


@pytest.mark.parametrize(
    "setting", ["pull_request, push", " push ,pull_request,", "pull_request,,push"]
)
def test_run_rerun_matches_the_event_against_every_listed_entry(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path, setting: str
) -> None:
    """The setting is split on commas, each entry stripped, and empty ones dropped."""
    monkeypatch.setenv("GITHUB_RERUN_EVENTS", setting)

    result = scripts.run_rerun({"repo": "o/n", "run_id": 12})

    assert result["exit_code"] == 0
    assert len(_calls(gh_log)) == 2


def test_run_rerun_refuses_a_run_whose_event_is_unlisted(gh_log: Path) -> None:
    """A push run is refused, naming the event, and the log holds the read alone."""
    stderr = _rerun(12)

    assert stderr == (
        "github plugin refused: run 12 was triggered by 'push', "
        "which GITHUB_RERUN_EVENTS does not list\n"
    )
    assert _calls(gh_log) == [_read_of_run(12)]


def test_run_rerun_returns_a_failed_reads_result_and_sends_no_post(
    gh_log: Path,
) -> None:
    """A read that exits non-zero is the result, and no POST follows."""
    result = scripts.run_rerun({"repo": "o/n", "run_id": 13})

    assert result == {"exit_code": 1, "stdout": "", "stderr": "HTTP 404: Not Found\n"}
    assert _calls(gh_log) == [_read_of_run(13)]


def test_run_rerun_refuses_a_read_that_prints_no_event_name(gh_log: Path) -> None:
    """A run with no event prints an empty line; it is refused, and no POST follows."""
    stderr = _rerun(14)

    assert stderr == "github plugin refused: run 14 printed no event name\n"
    assert _calls(gh_log) == [_read_of_run(14)]


@pytest.mark.parametrize(
    ("setting", "reason"),
    [
        (None, "GITHUB_RERUN_EVENTS is not set or names no event"),
        ("", "GITHUB_RERUN_EVENTS is not set or names no event"),
        (" , ,, ", "GITHUB_RERUN_EVENTS is not set or names no event"),
        ("pull-request", "GITHUB_RERUN_EVENTS entry 'pull-request' is not"),
        ("Push", "GITHUB_RERUN_EVENTS entry 'Push' is not"),
        ("pull_request, push2", "GITHUB_RERUN_EVENTS entry 'push2' is not"),
        ("pull_request,a b", "GITHUB_RERUN_EVENTS entry 'a b' is not"),
    ],
    ids=["unset", "empty", "commas-and-spaces", "hyphen", "capital", "digit", "space"],
)
def test_run_rerun_refuses_every_call_under_a_missing_or_malformed_setting(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path, setting: str | None, reason: str
) -> None:
    """Without a usable GITHUB_RERUN_EVENTS the call is refused before gh runs."""
    if setting is None:
        monkeypatch.delenv("GITHUB_RERUN_EVENTS")
    else:
        monkeypatch.setenv("GITHUB_RERUN_EVENTS", setting)

    stderr = _rerun(11)

    assert stderr.startswith(f"github plugin refused: {reason}")
    assert not gh_log.exists()


def _read_of_pull_request(number: int) -> list[str]:
    """Return the argv of the read of pull request number on o/n that pr_merge makes."""
    return ["api", "--jq", PR_HEAD_JQ, f"repos/o/n/pulls/{number}"]


def _merge_of(number: int, method: str = "squash") -> list[str]:
    """Return the argv of pr_merge's merge of pull request number on o/n at SHA."""
    return [
        "api",
        "-X",
        "PUT",
        f"repos/o/n/pulls/{number}/merge",
        "-f",
        f"sha={SHA}",
        "-f",
        f"merge_method={method}",
    ]


def _merge(number: int, head_sha: str = SHA) -> scripts.ScriptResult:
    """Run run_script for pr_merge of pull request number at head_sha."""
    stdin = json.dumps({"repo": "o/n", "pr_number": number, "head_sha": head_sha})
    return scripts.run_script("pr_merge", stdin.encode())


def _refusal(reason: str) -> scripts.ScriptResult:
    """Return the result of a call the plugin refuses for reason."""
    return {
        "exit_code": 2,
        "stdout": "",
        "stderr": f"github plugin refused: {reason}\n",
    }


def test_pr_merge_reads_the_pull_request_then_merges_it_at_head_sha(
    gh_log: Path,
) -> None:
    """The read comes first, then the merge at head_sha by the grant's method.

    gh's result for the merge is the result.
    """
    result = scripts.pr_merge({"repo": "o/n", "pr_number": 31, "head_sha": SHA})

    assert result == _echo(*_merge_of(31))
    assert _calls(gh_log) == [_read_of_pull_request(31), _merge_of(31)]


def test_pr_merge_takes_the_pr_number_as_decimal_digits(gh_log: Path) -> None:
    """A pr_number of 31.0, which JSON Schema counts an integer, reads and merges 31."""
    result = scripts.pr_merge({"repo": "o/n", "pr_number": 31.0, "head_sha": SHA})

    assert result["exit_code"] == 0
    assert _calls(gh_log) == [_read_of_pull_request(31), _merge_of(31)]


@pytest.mark.parametrize(
    "setting",
    [
        "task/, release/",
        " hotfix/ ,release/,",
        "task/,,release/",
        "rel",
        "release/next",
    ],
)
def test_pr_merge_matches_the_head_branch_against_every_listed_prefix(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path, setting: str
) -> None:
    """A head branch that starts with any listed entry merges.

    The setting is split on commas, each entry stripped, and empty ones dropped.
    """
    monkeypatch.setenv("GITHUB_MERGE_HEAD_PREFIXES", setting)

    result = _merge(31)

    assert result == _echo(*_merge_of(31))
    assert len(_calls(gh_log)) == 2


@pytest.mark.parametrize(
    ("setting", "method"),
    [(" squash ", "squash"), ("merge\n", "merge"), ("\trebase", "rebase")],
)
def test_pr_merge_sends_the_grants_method_stripped(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path, setting: str, method: str
) -> None:
    """GITHUB_MERGE_METHOD is stripped, and the merge sends it as merge_method."""
    monkeypatch.setenv("GITHUB_MERGE_METHOD", setting)

    result = _merge(31)

    assert result == _echo(*_merge_of(31, method))
    assert _calls(gh_log)[1] == _merge_of(31, method)


@pytest.mark.parametrize(
    ("number", "head_sha", "reason"),
    [
        (
            32,
            SHA,
            "pull request 32 has the head branch 'task/x', "
            "which GITHUB_MERGE_HEAD_PREFIXES does not cover",
        ),
        (33, SHA, "pull request 33 is closed, not open"),
        (34, SHA, "pull request 34 comes from another repository"),
        (35, SHA, "pull request 35 comes from another repository"),
        (36, SHA, f"pull request 36 has the head {'f' * 40}, not head_sha"),
        (31, "a" * 40, f"pull request 31 has the head {SHA}, not head_sha"),
        (38, SHA, "pull request 38 printed no head to check"),
        (39, SHA, "pull request 39 is closed, not open"),
        (40, SHA, "pull request 40 comes from another repository"),
        (
            41,
            SHA,
            "pull request 41 has the head branch 'task/x', "
            "which GITHUB_MERGE_HEAD_PREFIXES does not cover",
        ),
    ],
    ids=[
        "unlisted-branch",
        "closed",
        "fork",
        "deleted-fork",
        "other-head",
        "head-sha-not-read",
        "not-json",
        "state-checked-first",
        "repository-checked-before-branch",
        "branch-checked-before-head",
    ],
)
def test_pr_merge_refuses_a_pull_request_after_the_read_alone(
    gh_log: Path, number: int, head_sha: str, reason: str
) -> None:
    """Each refusal after the read names its reason, and no merge is sent."""
    result = _merge(number, head_sha)

    assert result == _refusal(reason)
    assert _calls(gh_log) == [_read_of_pull_request(number)]


def test_pr_merge_returns_a_failed_reads_result_and_sends_no_merge(
    gh_log: Path,
) -> None:
    """A read that exits non-zero is the result, and no merge follows."""
    result = _merge(37)

    assert result == {"exit_code": 1, "stdout": "", "stderr": "HTTP 404: Not Found\n"}
    assert _calls(gh_log) == [_read_of_pull_request(37)]


PREFIXES_NOT_SET = (
    "GITHUB_MERGE_HEAD_PREFIXES is not set or names no prefix; the grant's env sets it"
)
METHOD_NOT_SET = (
    "GITHUB_MERGE_METHOD is not set; the grant's env sets it to squash, merge, "
    "or rebase"
)


@pytest.mark.parametrize(
    ("prefixes", "method", "reason"),
    [
        (None, "squash", PREFIXES_NOT_SET),
        ("", "squash", PREFIXES_NOT_SET),
        (" , ,, ", "squash", PREFIXES_NOT_SET),
        *[
            (
                f"release/,{entry}",
                "squash",
                f"GITHUB_MERGE_HEAD_PREFIXES entry '{entry}' is not a branch prefix",
            )
            for entry in ("-x", "/release", ".x", "release/ next", "rel*", "räl")
        ],
        ("release/", None, METHOD_NOT_SET),
        ("release/", "", METHOD_NOT_SET),
        ("release/", " \n", METHOD_NOT_SET),
        *[
            (
                "release/",
                method,
                f"GITHUB_MERGE_METHOD '{method}' is not squash, merge, or rebase",
            )
            for method in ("Squash", "fast-forward", "squash,merge", "squash merge")
        ],
        (None, None, PREFIXES_NOT_SET),
        ("rel*", "fast-forward", "GITHUB_MERGE_HEAD_PREFIXES entry 'rel*' is not"),
    ],
)
def test_pr_merge_refuses_every_call_under_a_missing_or_malformed_setting(
    monkeypatch: pytest.MonkeyPatch,
    gh_log: Path,
    prefixes: str | None,
    method: str | None,
    reason: str,
) -> None:
    """Without usable settings the call is refused before gh runs.

    The prefix list is checked before the method.
    """
    for name, setting in (
        ("GITHUB_MERGE_HEAD_PREFIXES", prefixes),
        ("GITHUB_MERGE_METHOD", method),
    ):
        if setting is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, setting)

    stderr = _merge(31)["stderr"]

    assert stderr.startswith(f"github plugin refused: {reason}")
    assert stderr.endswith("\n")
    assert not gh_log.exists()


def test_pull_request_head_reads_a_deleted_forks_null_head_repository() -> None:
    """A null head_repo, as GitHub prints for a deleted fork, is read as None."""
    stdout = json.dumps(
        {
            "state": "open",
            "head_ref": "release/next",
            "head_sha": SHA,
            "head_repo": None,
            "base_repo": "o/n",
        }
    )

    head = scripts.pull_request_head("35", stdout)

    assert head == scripts.PullRequestHead(
        state="open",
        head_ref="release/next",
        head_sha=SHA,
        head_repo=None,
        base_repo="o/n",
    )


HEAD_FIELDS = {
    "state": "open",
    "head_ref": "release/next",
    "head_sha": SHA,
    "head_repo": "o/n",
    "base_repo": "o/n",
}


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        "",
        "[" * 100_000,
        "null",
        "[]",
        '"open"',
        json.dumps([HEAD_FIELDS]),
        *[
            json.dumps({**HEAD_FIELDS, name: value})
            for name in ("state", "head_ref", "head_sha", "base_repo")
            for value in (None, 1, ["open"])
        ],
        json.dumps({**HEAD_FIELDS, "head_repo": 1}),
        *[
            json.dumps({key: HEAD_FIELDS[key] for key in HEAD_FIELDS if key != missing})
            for missing in HEAD_FIELDS
        ],
    ],
)
def test_pull_request_head_refuses_a_read_that_is_not_a_head(stdout: str) -> None:
    """Anything but an object of four strings and a string-or-null head_repo fails."""
    with pytest.raises(
        scripts.RefusalError, match="^pull request 9 printed no head to check$"
    ):
        scripts.pull_request_head("9", stdout)


USER_TOKEN = "ghp_" + "u" * 36
UPLOAD_TARGET_QUERY = (
    "query UploadTarget($owner: String!, $name: String!) {"
    " repository(owner: $owner, name: $name) { databaseId viewerPermission } }"
)
IMAGE_UPLOAD_URL = "https://uploads.github.com/user-attachments/assets"
ASSET_URL = "https://github.com/user-attachments/assets/fake-"
NOT_A_USERS_TOKEN = (
    "GH_TOKEN is not a user's token, and GitHub takes an image only from one"
)


@pytest.fixture
def image_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make tmp_path/root the one root, under a user's token and any repo of o."""
    root = tmp_path / "root"
    root.mkdir()
    for name in ("first.png", "second.jpg", "upload-fails.png", "unopened.png"):
        (root / name).write_bytes(name.encode())
    monkeypatch.setenv("AGENT_PROXY_ROOTS", json.dumps([str(root)]))
    monkeypatch.setenv("GITHUB_REPOS", "o/*")
    monkeypatch.setenv("GH_TOKEN", USER_TOKEN)
    monkeypatch.delenv("GITHUB_PR_ATTACHMENTS", raising=False)
    return root


def _upload(*paths: Path, repo: str = "o/n") -> scripts.ScriptResult:
    """Run run_script for image_upload of paths to repo."""
    arguments = {"repo": repo, "images": [{"path": str(path)} for path in paths]}
    return scripts.run_script("image_upload", json.dumps(arguments).encode())


def _image_refusal(reason: str) -> dict[str, object]:
    """Return the result of an image_upload that the plugin refuses for reason."""
    return {**_refusal(reason), "images": []}


def _read_of_target(name: str = "n") -> list[str]:
    """Return the argv of image_upload's read of repository o/name."""
    return [
        "api",
        "graphql",
        "-f",
        f"query={UPLOAD_TARGET_QUERY}",
        "-f",
        "owner=o",
        "-f",
        f"name={name}",
        "--jq",
        ".data.repository",
    ]


def _input_path(call: list[str]) -> str:
    """Return the --input path of an upload's argv."""
    return call[call.index("--input") + 1]


def _uploaded_names(log: Path) -> list[str]:
    """Return the name of each upload the stub gh logged after the read, in order."""
    return [parse_qs(call[-1].partition("?")[2])["name"][0] for call in _calls(log)[1:]]


def test_image_upload_reads_the_repository_then_uploads_each_image(
    image_root: Path, gh_log: Path
) -> None:
    """The read gives the repository's ID, and one gh api POST follows per image."""
    _upload(image_root / "first.png", image_root / "second.jpg")

    read, *uploads = _calls(gh_log)
    assert read == _read_of_target()
    assert uploads == [
        [
            "api",
            "-X",
            "POST",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            "Content-Type: application/octet-stream",
            "--input",
            _input_path(upload),
            f"{IMAGE_UPLOAD_URL}?{query}",
        ]
        for upload, query in zip(
            uploads,
            [
                "name=first.png&content_type=image%2Fpng&repository_id=7",
                "name=second.jpg&content_type=image%2Fjpeg&repository_id=7",
            ],
            strict=True,
        )
    ]


def test_image_upload_returns_each_images_path_and_url_in_order(
    image_root: Path,
) -> None:
    """A whole upload is exit 0, no streams, and each path as given with its URL."""
    first, second = image_root / "first.png", image_root / "second.jpg"

    result = _upload(second, first)

    assert result == {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "images": [
            {"path": str(second), "url": f"{ASSET_URL}second.jpg"},
            {"path": str(first), "url": f"{ASSET_URL}first.png"},
        ],
    }


def test_image_upload_gives_gh_the_descriptor_of_the_checked_file(
    image_root: Path, gh_log: Path
) -> None:
    """The --input path names this process's descriptor, not the agent's file.

    It still leads to the checked bytes after the agent's name changes.
    """
    first = image_root / "first.png"
    _upload(first)
    first.unlink()
    first.write_bytes(b"other bytes")

    path = _input_path(_calls(gh_log)[1])

    assert re.fullmatch(rf"/proc/{os.getpid()}/fd/\d+", path)
    assert Path(path).read_bytes() == b"first.png"


def test_image_upload_encodes_a_base_name_whole(image_root: Path, gh_log: Path) -> None:
    """A name's query characters, spaces, and gh's placeholders are all encoded."""
    image = image_root / "a b&c#{owner}:name=é?.png"
    image.write_bytes(b"x")

    result = _upload(image)

    assert result["exit_code"] == 0
    assert _calls(gh_log)[1][-1] == (
        f"{IMAGE_UPLOAD_URL}?name=a+b%26c%23%7Bowner%7D%3Aname%3D%C3%A9%3F.png"
        "&content_type=image%2Fpng&repository_id=7"
    )


def test_image_upload_names_a_symlink_by_its_own_name(
    image_root: Path, gh_log: Path
) -> None:
    """A symlink a.png to second.jpg uploads as a.png and image/png."""
    link = image_root / "a.png"
    link.symlink_to(image_root / "second.jpg")

    _upload(link)

    upload = _calls(gh_log)[1]
    assert upload[-1] == (
        f"{IMAGE_UPLOAD_URL}?name=a.png&content_type=image%2Fpng&repository_id=7"
    )
    assert Path(_input_path(upload)).read_bytes() == b"second.jpg"


@pytest.mark.parametrize("setting", ["off", "yes"])
def test_image_upload_runs_under_any_attach_setting(
    image_root: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """GITHUB_PR_ATTACHMENTS has no say in image_upload."""
    monkeypatch.setenv("GITHUB_PR_ATTACHMENTS", setting)

    assert _upload(image_root / "first.png")["exit_code"] == 0


@pytest.mark.parametrize("prefix", ["ghp_", "github_pat_", "gho_", "ghu_"])
def test_image_upload_accepts_each_kind_of_users_token(
    image_root: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    """Each prefix gh uploads with is accepted."""
    monkeypatch.setenv("GH_TOKEN", f"{prefix}x")

    assert _upload(image_root / "first.png")["exit_code"] == 0


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        ("ghs_x", NOT_A_USERS_TOKEN),
        ("ghr_x", NOT_A_USERS_TOKEN),
        ("x-ghp_x", NOT_A_USERS_TOKEN),
        ("0123456789abcdef", NOT_A_USERS_TOKEN),
        ("", "GH_TOKEN is not set"),
        ("ghp_x\ny", "GH_TOKEN holds a character that is not visible ASCII"),
    ],
)
def test_image_upload_refuses_a_token_that_is_not_a_users_before_the_images(
    image_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    gh_log: Path,
    token: str,
    reason: str,
) -> None:
    """The token is judged first, so a missing image is not the reason."""
    monkeypatch.setenv("GH_TOKEN", token)

    result = _upload(image_root / "missing.png")

    assert result == _image_refusal(reason)
    assert not gh_log.exists()


def test_image_upload_checks_every_image_before_gh_runs(
    image_root: Path, gh_log: Path
) -> None:
    """A second image that fails its check is the refusal, and nothing uploads."""
    video = image_root / "demo.mp4"
    video.write_bytes(b"x")

    result = _upload(image_root / "first.png", video)

    assert result == _image_refusal(
        f"image_upload path '{video}' is not a png, jpg, jpeg, gif, or webp file"
    )
    assert not gh_log.exists()


def test_image_upload_returns_a_failed_reads_result_and_uploads_nothing(
    image_root: Path, gh_log: Path
) -> None:
    """A read that exits non-zero is the result, with images empty."""
    result = _upload(image_root / "first.png", repo="o/missing")

    assert result == {
        "exit_code": 1,
        "stdout": '{"data":{}}',
        "stderr": "gh: Could not resolve to a Repository\n",
        "images": [],
    }
    assert _calls(gh_log) == [_read_of_target("missing")]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("no-id", "repository 'o/no-id' printed no ID and permission to check"),
        (
            "read-only",
            "the token's user has READ on repository 'o/read-only', "
            "and an upload needs write access",
        ),
    ],
)
def test_image_upload_refuses_a_repository_after_the_read_alone(
    image_root: Path, gh_log: Path, name: str, reason: str
) -> None:
    """A read with no ID, or without write access, is refused before any upload."""
    result = _upload(image_root / "first.png", repo=f"o/{name}")

    assert result == _image_refusal(reason)
    assert _calls(gh_log) == [_read_of_target(name)]


@pytest.mark.parametrize("permission", ["ADMIN", "MAINTAIN", "WRITE"])
def test_writable_repository_id_returns_the_id_under_write_access(
    permission: str,
) -> None:
    """Each permission that includes write gives the repository's ID."""
    stdout = json.dumps({"databaseId": 7, "viewerPermission": permission})

    assert scripts.writable_repository_id("o/n", stdout) == 7


@pytest.mark.parametrize("permission", ["READ", "TRIAGE", "", "write"])
def test_writable_repository_id_refuses_any_other_permission(permission: str) -> None:
    """Any permission but the three is refused by name."""
    stdout = json.dumps({"databaseId": 7, "viewerPermission": permission})

    with pytest.raises(scripts.RefusalError) as refused:
        scripts.writable_repository_id("o/n", stdout)

    assert str(refused.value) == (
        f"the token's user has {permission} on repository 'o/n', "
        "and an upload needs write access"
    )


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not json",
        "[" * 100_000,
        "null",
        "[]",
        '{"databaseId":7}',
        '{"viewerPermission":"ADMIN"}',
        *[
            json.dumps({"databaseId": database_id, "viewerPermission": "ADMIN"})
            for database_id in (0, -7, 7.0, "7", None, True)
        ],
        *[
            json.dumps({"databaseId": 7, "viewerPermission": permission})
            for permission in (None, 1, ["ADMIN"])
        ],
    ],
)
def test_writable_repository_id_refuses_a_read_without_an_id_and_a_permission(
    stdout: str,
) -> None:
    """Anything but an object of a positive integer ID and a string is refused."""
    with pytest.raises(
        scripts.RefusalError,
        match="^repository 'o/n' printed no ID and permission to check$",
    ):
        scripts.writable_repository_id("o/n", stdout)


def test_image_upload_stops_at_the_first_image_that_fails(
    image_root: Path, gh_log: Path
) -> None:
    """The result holds the images before the failed one, and names that one.

    stdout is GitHub's answer for the failed image, and the third never uploads.
    """
    first, fails = image_root / "first.png", image_root / "upload-fails.png"

    result = _upload(first, fails, image_root / "second.jpg")

    assert result == {
        "exit_code": 1,
        "stdout": '{"message":"Validation Failed"}',
        "stderr": f"could not upload {fails}: gh: Validation Failed (HTTP 422)\n",
        "images": [{"path": str(first), "url": f"{ASSET_URL}first.png"}],
    }
    assert _uploaded_names(gh_log) == ["first.png", "upload-fails.png"]


def test_image_upload_names_the_callers_path_where_gh_quotes_its_own(
    image_root: Path,
) -> None:
    """The descriptor's path in gh's stderr comes back as the caller's path."""
    unopened = image_root / "unopened.png"

    result = _upload(unopened)

    assert result["stderr"] == (
        f"could not upload {unopened}: open {unopened}: permission denied\n"
    )


def test_image_upload_fails_on_an_answer_without_an_asset_url(
    image_root: Path,
) -> None:
    """A gh that exits 0 with no asset URL is exit 1, with the answer on stdout."""
    first, no_url = image_root / "first.png", image_root / "no-url.png"
    no_url.write_bytes(b"x")

    result = _upload(first, no_url)

    assert result == {
        "exit_code": 1,
        "stdout": "{}",
        "stderr": f"could not upload {no_url}: GitHub's answer holds no asset URL\n",
        "images": [{"path": str(first), "url": f"{ASSET_URL}first.png"}],
    }


def test_asset_url_returns_the_url_of_an_uploaded_image() -> None:
    """An answer whose url is an asset link gives that link."""
    url = "https://github.com/user-attachments/assets/0a1B-2_c.d"

    assert scripts.asset_url(json.dumps({"id": 1, "url": url})) == url


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "<html>",
        "[" * 100_000,
        "null",
        json.dumps([{"url": f"{ASSET_URL}1"}]),
        "{}",
        *[
            json.dumps({"url": url})
            for url in (
                None,
                1,
                "",
                "https://github.com/user-attachments/assets/",
                f"{ASSET_URL}1/2",
                f"{ASSET_URL}1?x=y",
                f"{ASSET_URL}1)",
                f"{ASSET_URL}é",
                f"{ASSET_URL}1\n",
                f" {ASSET_URL}1",
                "http://github.com/user-attachments/assets/1",
                "https://githubXcom/user-attachments/assets/1",
                "https://github.com.evil.invalid/user-attachments/assets/1",
                "https://github.com/user-attachments/files/1",
            )
        ],
    ],
)
def test_asset_url_is_none_for_an_answer_that_holds_none(stdout: str) -> None:
    """Anything but an object whose url is an asset link, whole, gives None."""
    assert scripts.asset_url(stdout) is None


@pytest.mark.parametrize(
    "names",
    [["first.png"], ["first.png", "upload-fails.png"], ["missing.png"]],
    ids=["uploaded", "partial", "refused"],
)
def test_image_uploads_token_shows_in_no_result_and_no_argument(
    image_root: Path, gh_log: Path, names: list[str]
) -> None:
    """The token reaches gh through the environment alone."""
    result = _upload(*[image_root / name for name in names])

    logged = gh_log.read_text() if gh_log.exists() else ""
    assert USER_TOKEN not in json.dumps(result) + logged


def test_run_script_runs_the_named_action_on_its_json_input() -> None:
    """The input on stdin is decoded and given to the action of that name."""
    stdin = json.dumps({"repo": "o/n", "pr_number": 5}).encode()

    result = scripts.run_script("pr_close", stdin)

    assert result == _echo("pr", "close", "5", "--repo", "o/n")


def test_run_script_returns_a_refusal_as_a_result() -> None:
    """A refusal is exit code 2, no stdout, and the prefixed reason on stderr."""
    stdin = json.dumps({"repo": "o/n", "pr_number": 9}).encode()

    result = scripts.run_script("pr_fetch", stdin)

    assert result == {
        "exit_code": 2,
        "stdout": "",
        "stderr": "github plugin refused: "
        "gh api repos/o/n/pulls/9/comments did not print JSON\n",
    }


def test_script_inputs_cover_every_script_action() -> None:
    """The inputs below name one input for each script action."""
    assert set(SCRIPT_INPUTS) == set(scripts.ACTIONS)


@pytest.mark.parametrize("name", sorted(SCRIPT_INPUTS))
def test_run_script_refuses_an_unlisted_repo_before_the_action_runs(
    monkeypatch: pytest.MonkeyPatch, api: FakeApi, gh_log: Path, name: str
) -> None:
    """An unlisted repo is the refusal, and neither gh nor the API is called."""
    monkeypatch.setenv("GITHUB_REPOS", "other/*")

    result = scripts.run_script(name, json.dumps(SCRIPT_INPUTS[name]).encode())

    assert result == UNLISTED_REFUSAL | REFUSAL_EXTRAS.get(name, {})
    assert not gh_log.exists()
    assert api.seen == []


@pytest.mark.parametrize("name", GH_SCRIPT_ACTIONS)
def test_run_script_runs_an_action_on_a_listed_repo(gh_log: Path, name: str) -> None:
    """A listed repo runs the action, and the result is the action's own."""
    stdin = json.dumps(SCRIPT_INPUTS[name]).encode()

    result = scripts.run_script(name, stdin)

    assert result == scripts.ACTIONS[name](SCRIPT_INPUTS[name])
    assert result["exit_code"] == 0


def test_run_script_runs_job_log_url_on_a_listed_repo(api: FakeApi) -> None:
    """A listed repo lets job_log_url ask the API for the log URL."""
    url = api.redirect(1)
    stdin = json.dumps(SCRIPT_INPUTS["job_log_url"]).encode()

    result = scripts.run_script("job_log_url", stdin)

    assert result == {"exit_code": 0, "stdout": f"{url}\n", "stderr": ""}


def test_run_script_refuses_without_a_repository_list(
    monkeypatch: pytest.MonkeyPatch, gh_log: Path
) -> None:
    """An unset GITHUB_REPOS refuses the call before gh runs."""
    monkeypatch.delenv("GITHUB_REPOS")
    stdin = json.dumps(SCRIPT_INPUTS["pr_close"]).encode()

    result = scripts.run_script("pr_close", stdin)

    assert result == {
        "exit_code": 2,
        "stdout": "",
        "stderr": "github plugin refused: "
        "GITHUB_REPOS is not set or names no repository; the grant's env sets it\n",
    }
    assert not gh_log.exists()


def test_run_script_checks_pr_creates_repo_and_never_its_head() -> None:
    """A head on another owner's fork runs, since pr_create checks repo alone."""
    arguments = {**SCRIPT_INPUTS["pr_create"], "head": "fork-owner:task/x"}

    result = scripts.run_script("pr_create", json.dumps(arguments).encode())

    assert result == _echo(
        "pr",
        "create",
        "--repo",
        "o/n",
        "--base=main",
        "--head=fork-owner:task/x",
        "--title=t",
        "--body=b",
    )

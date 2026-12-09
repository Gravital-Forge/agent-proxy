import asyncio
import contextlib
import errno
import hashlib
import http.client
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO
from urllib.parse import urlsplit

import pytest
import uvicorn
from egress_fakes import RecordingEgress
from fastmcp import Client
from fastmcp.client.client import CallToolResult
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.http import StarletteWithLifespan

from agent_proxy.audit import AuditError, AuditRecord, AuditWriter, tail
from agent_proxy.auth import TokenStore
from agent_proxy.config import InstanceConfig
from agent_proxy.errors import ProxyError
from agent_proxy.mcp import (
    REFUSAL_PREFIX,
    UPLOAD_CREATE_DESCRIPTION,
    UPLOAD_CREATE_TOOL,
    UPLOAD_DELETE_DESCRIPTION,
    UPLOAD_DELETE_TOOL,
    UPLOAD_PUT_ACTION,
    CallGateway,
    PutRefusedError,
    UploadPut,
    UploadSecretRedactor,
    build_app,
)
from agent_proxy.plugins import Manifest, parse_manifest
from agent_proxy.providers import ProvidedCredentials
from agent_proxy.reload import LiveConfig, Snapshot
from agent_proxy.runner import CageCall, CageTimeoutError, InputError, Outcome
from agent_proxy.selfcheck import SELF_CHECK_TOOL, CheckEntry, CheckReport
from agent_proxy.uploads import UPLOAD_LIFETIME, UploadStore

WAIT_SECONDS = 10
AGENT_TREE = "/srv/agents/alpha"
TOOLS_IMAGE = "ghcr.io/example/tools@sha256:" + "a" * 64
OTHER_IMAGE = "ghcr.io/example/other@sha256:" + "b" * 64
UNKNOWN_TOKEN = "apx_" + "x" * 43
TOKEN_REFUSAL = "the bearer token is missing, unknown, revoked, or expired"
TOKEN_STORE_REFUSAL = "the token store could not be read"
RAN_AUDIT_REFUSAL = re.compile(
    r"the action ran and may have taken effect, but the audit log could not record"
    r" call [0-9a-f]{32}, so its result is withheld; check what it changed before"
    r" a retry"
)
NOT_SQLITE = b"this file is not a SQLite database\n" * 8
ECHO_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}
INSPECT_SCHEMA = {
    "type": "object",
    "properties": {"target": {"$ref": "#/$defs/target"}},
    "required": ["target"],
    "$defs": {"target": {"type": "string", "minLength": 1}},
}
ECHO_ACTION = {
    "kind": "command",
    "input_schema": ECHO_SCHEMA,
    "credentials": [],
    "timeout": "10s",
    "argv": ["echo"],
    "parameters": [{"name": "text", "as": "positional"}],
    "passthrough_args": False,
}
INSPECT_ACTION = {
    "kind": "script",
    "input_schema": INSPECT_SCHEMA,
    "credentials": [],
    "timeout": "10s",
    "executable": "/plugin/inspect",
    "output_schema": {"type": "object"},
}
ATTACH_ACTION = {
    "kind": "script",
    "input_schema": {"type": "object", "properties": {"file": {"type": "string"}}},
    "credentials": [],
    "timeout": "10s",
    "executable": "/plugin/attach",
    "output_schema": {"type": "object"},
    "upload_inputs": ["file"],
}


def _manifest(actions: dict[str, object]) -> Manifest:
    return parse_manifest(json.dumps({"actions": actions}).encode())


def _grant() -> dict[str, object]:
    return {"roots": [], "domains": [], "credentials": {}}


MAX_UPLOAD_BYTES = 16
CONFIG = InstanceConfig.model_validate(
    {
        "agent_tree": AGENT_TREE,
        "overflow_dir": f"{AGENT_TREE}/overflow",
        "max_cages": 2,
        "uploads_enabled": True,
        "plugins": {"tools": TOOLS_IMAGE, "other": OTHER_IMAGE},
        "scopes": {
            "dev": {"grants": {"tools.echo": _grant(), "tools.inspect": _grant()}},
            "ops": {"grants": {"other.status": _grant()}},
            "media": {"grants": {"other.attach": _grant()}},
        },
    }
).model_copy(update={"max_upload_size": MAX_UPLOAD_BYTES})
MANIFESTS = MappingProxyType(
    {
        "tools": _manifest({"echo": ECHO_ACTION, "inspect": INSPECT_ACTION}),
        "other": _manifest({"status": ECHO_ACTION, "attach": ATTACH_ACTION}),
    }
)
SNAPSHOT = Snapshot(config=CONFIG, manifests=MANIFESTS, warnings=())
UPLOADS_OFF = Snapshot(
    config=CONFIG.model_copy(update={"uploads_enabled": False}),
    manifests=MANIFESTS,
    warnings=(),
)
FILE_BYTES = b"report figure"
PUT_NOT_FOUND = "no live upload takes this URL"
AUDIT_REFUSAL = re.compile(
    r"the audit log could not record call [0-9a-f]{32}, so its result is withheld"
)
LATCH_RECORD = AuditRecord(
    timestamp=datetime(2026, 9, 30, tzinfo=UTC),
    call_id="0" * 32,
    token_name=None,
    scope=None,
    action="tools_echo",
    arguments={},
    exit_code=None,
    duration_ms=0,
    stdout_bytes=None,
    stderr_bytes=None,
    truncated=False,
    refusal="latch",
)
ECHO_OUTCOME = Outcome(
    content={"exit_code": 0, "stdout": {"text": "hello\n"}},
    exit_code=0,
    duration_ms=42,
    stdout_bytes=6,
    stderr_bytes=0,
    truncated=False,
)
FAILED_SCRIPT = Outcome(
    content={"exit_code": 3, "stderr": {"text": "boom\n"}},
    exit_code=3,
    duration_ms=7,
    stdout_bytes=0,
    stderr_bytes=5,
    truncated=False,
)
SELF_CHECK_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}
CHECKS = (
    CheckEntry(
        check="root",
        subject=f"{AGENT_TREE}/absent",
        ok=False,
        detail=f"root '{AGENT_TREE}/absent' does not exist",
    ),
)


class FakeSelfCheck:
    """A self-check that reports CHECKS for every scope it runs."""

    def run(self, snapshot: Snapshot, scope_name: str) -> CheckReport:
        """Return the report of scope_name."""
        return CheckReport(scope=scope_name, checks=CHECKS)


class FakeRunner:
    """A cage runner that records each call and returns or raises a set result."""

    def __init__(self) -> None:
        """Return ECHO_OUTCOME until result is changed."""
        self.result: Outcome | ProxyError = ECHO_OUTCOME
        self.calls: list[CageCall] = []

    def run(self, call: CageCall) -> Outcome:
        """Record call, then return or raise result."""
        self.calls.append(call)
        if isinstance(self.result, ProxyError):
            raise self.result
        return self.result


class CollectingHandler(logging.Handler):
    """Keeps the message of every record it receives."""

    def __init__(self) -> None:
        """Start with no messages, at the lowest level."""
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record's message."""
        self.messages.append(record.getMessage())


class ShiftedClock:
    """The current UTC time, moved by a settable shift."""

    def __init__(self) -> None:
        """Start with no shift."""
        self.shift = timedelta(0)

    def __call__(self) -> datetime:
        """Return the shifted current time."""
        return datetime.now(UTC) + self.shift


@dataclass
class Served:
    url: str
    runner: FakeRunner
    dev_token: str
    ops_token: str
    retired_token: str
    media_token: str
    tokens_path: Path
    audit: AuditWriter
    audit_dir: Path
    live: LiveConfig
    uploads: UploadStore
    uploads_clock: ShiftedClock
    uploads_path: Path
    gateway: CallGateway


@contextlib.contextmanager
def _serving(app: StarletteWithLifespan) -> Iterator[str]:
    """Serve app on a free loopback port on a uvicorn thread; yield its MCP URL."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0))
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    deadline = time.monotonic() + WAIT_SECONDS
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            pytest.fail(f"the test server did not start within {WAIT_SECONDS}s")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(WAIT_SECONDS)
        if thread.is_alive():
            pytest.fail(f"the test server did not stop within {WAIT_SECONDS}s")


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    """Serve build_app over a gateway with real stores and a fake runner."""
    tokens_path = tmp_path / "tokens.sqlite3"
    store = TokenStore(tokens_path)
    runner = FakeRunner()
    audit = AuditWriter(tmp_path / "audit")
    live = LiveConfig(SNAPSHOT, RecordingEgress())
    uploads_clock = ShiftedClock()
    uploads = UploadStore(tmp_path, uploads_clock)
    gateway = CallGateway(
        store,
        live,
        runner,
        ProvidedCredentials(runner, audit, lambda: datetime.now(UTC)),
        FakeSelfCheck(),
        audit,
        uploads,
        lambda: datetime.now(UTC),
    )
    tokens = {
        "dev": store.mint("dev-bot", "dev", None),
        "ops": store.mint("ops-bot", "ops", None),
        "retired": store.mint("old-bot", "retired", None),
        "media": store.mint("media-bot", "media", None),
    }
    with _serving(build_app(gateway)) as url:
        yield Served(
            url,
            runner,
            tokens["dev"],
            tokens["ops"],
            tokens["retired"],
            tokens["media"],
            tokens_path,
            audit,
            tmp_path / "audit",
            live,
            uploads,
            uploads_clock,
            tmp_path / "uploads.sqlite3",
            gateway,
        )


def _list(url: str, token: str | None) -> dict[str, object]:
    """Return each listed tool's input schema by tool name."""

    async def listing() -> dict[str, object]:
        async with Client(StreamableHttpTransport(url, auth=token)) as client:
            return {tool.name: tool.input_schema for tool in await client.list_tools()}

    return asyncio.run(listing())


def _call(
    url: str,
    token: str | None,
    tool: str,
    arguments: dict[str, object],
    *,
    raise_on_error: bool = True,
) -> CallToolResult:
    async def calling() -> CallToolResult:
        async with Client(StreamableHttpTransport(url, auth=token)) as client:
            return await client.call_tool(
                tool, arguments, raise_on_error=raise_on_error
            )

    return asyncio.run(calling())


def _compact(content: Mapping[str, object]) -> str:
    return json.dumps(content, separators=(",", ":"))


def _bearer(served: Served, who: str | None) -> str | None:
    return {
        None: None,
        "unknown": UNKNOWN_TOKEN,
        "dev": served.dev_token,
        "retired": served.retired_token,
    }[who]


def test_two_scopes_list_their_own_tools_with_verbatim_schemas(
    served: Served,
) -> None:
    """Each token lists its scope's tools with their schemas, and the self-check."""
    assert _list(served.url, served.dev_token) == {
        SELF_CHECK_TOOL: SELF_CHECK_SCHEMA,
        "tools_echo": ECHO_SCHEMA,
        "tools_inspect": INSPECT_SCHEMA,
    }
    assert _list(served.url, served.ops_token) == {
        SELF_CHECK_TOOL: SELF_CHECK_SCHEMA,
        "other_status": ECHO_SCHEMA,
    }


def test_a_scope_the_config_does_not_define_lists_the_self_check_alone(
    served: Served,
) -> None:
    """The self-check's schema reaches the client as the plain JSON schema."""
    assert _list(served.url, served.retired_token) == {
        SELF_CHECK_TOOL: SELF_CHECK_SCHEMA
    }


def test_the_self_checks_report_is_a_normal_result_with_structured_content(
    served: Served,
) -> None:
    """A failing report is a normal result: its content and its compact JSON text."""
    expected = CheckReport(scope="dev", checks=CHECKS).content()

    result = _call(
        served.url, served.dev_token, SELF_CHECK_TOOL, {}, raise_on_error=False
    )

    assert result.is_error is False
    assert result.structured_content == expected
    [text] = result.content
    assert text.text == _compact(expected)
    assert served.runner.calls == []


@pytest.mark.parametrize("who", [None, "unknown"], ids=["missing", "unknown"])
def test_a_token_that_does_not_authenticate_lists_nothing(
    served: Served, who: str | None
) -> None:
    """A missing or unknown token lists no tool, and is not an error."""
    assert _list(served.url, _bearer(served, who)) == {}


@pytest.mark.parametrize(
    ("who", "tool", "failure", "refusal"),
    [
        pytest.param(None, "tools_echo", None, TOKEN_REFUSAL, id="missing-token"),
        pytest.param("unknown", "tools_echo", None, TOKEN_REFUSAL, id="unknown-token"),
        pytest.param(
            "retired",
            "tools_echo",
            None,
            "scope 'retired' is not defined in the config in force",
            id="undefined-scope",
        ),
        pytest.param(
            "dev",
            "other_status",
            None,
            "tool 'other_status' is not granted to scope 'dev'",
            id="not-granted",
        ),
        pytest.param(
            "dev",
            "tools_echo",
            InputError("text: 3 is not of type 'string'"),
            "text: 3 is not of type 'string'",
            id="input",
        ),
        pytest.param(
            "dev",
            "tools_echo",
            CageTimeoutError("action 'echo' ran past its timeout of 10s"),
            "action 'echo' ran past its timeout of 10s",
            id="timeout",
        ),
    ],
)
def test_every_refusal_reaches_the_client_as_a_prefixed_tool_error(
    served: Served,
    who: str | None,
    tool: str,
    failure: ProxyError | None,
    refusal: str,
) -> None:
    """A refusal is a ToolError whose text is the prefix and the gateway's message."""
    if failure is not None:
        served.runner.result = failure

    with pytest.raises(ToolError) as caught:
        _call(served.url, _bearer(served, who), tool, {"text": "hello"})

    assert str(caught.value) == REFUSAL_PREFIX + refusal


def test_an_unreadable_token_store_reaches_the_client_as_a_prefixed_tool_error(
    served: Served,
) -> None:
    """A token store that is not SQLite refuses the call with its fixed message."""
    served.tokens_path.write_bytes(NOT_SQLITE)

    with pytest.raises(ToolError) as caught:
        _call(served.url, served.dev_token, "tools_echo", {"text": "hello"})

    assert str(caught.value) == REFUSAL_PREFIX + TOKEN_STORE_REFUSAL


def test_a_failed_audit_write_reaches_the_client_as_a_prefixed_tool_error(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ran call whose audit line cannot be written is refused, its result withheld."""

    def fail(record: AuditRecord) -> None:
        raise AuditError("the audit log cannot take the line")

    monkeypatch.setattr(served.audit, "write", fail)

    with pytest.raises(ToolError) as caught:
        _call(served.url, served.dev_token, "tools_echo", {"text": "hello"})

    message = str(caught.value)
    assert message.startswith(REFUSAL_PREFIX)
    assert RAN_AUDIT_REFUSAL.fullmatch(message.removeprefix(REFUSAL_PREFIX))


def test_a_failed_script_is_a_normal_result_carrying_its_content(
    served: Served,
) -> None:
    """A failed script is a normal result with structured content and its JSON text."""
    served.runner.result = FAILED_SCRIPT

    result = _call(
        served.url,
        served.dev_token,
        "tools_inspect",
        {"target": "src"},
        raise_on_error=False,
    )

    assert result.is_error is False
    assert result.structured_content == FAILED_SCRIPT.content
    [text] = result.content
    assert text.text == _compact(FAILED_SCRIPT.content)
    assert not text.text.startswith(REFUSAL_PREFIX)


def test_a_normal_result_carries_the_outcome_as_structured_content_and_text(
    served: Served,
) -> None:
    """A normal result's structured content is the outcome's, and its text the JSON."""
    result = _call(served.url, served.dev_token, "tools_echo", {"text": "hello"})

    assert result.is_error is False
    assert result.structured_content == ECHO_OUTCOME.content
    [text] = result.content
    assert text.text == _compact(ECHO_OUTCOME.content)
    [cage_call] = served.runner.calls
    assert cage_call.arguments == {"text": "hello"}


def _descriptions(url: str, token: str) -> dict[str, str | None]:
    """Return each listed tool's description by tool name."""

    async def listing() -> dict[str, str | None]:
        async with Client(StreamableHttpTransport(url, auth=token)) as client:
            return {tool.name: tool.description for tool in await client.list_tools()}

    return asyncio.run(listing())


def test_the_upload_tools_reach_the_client_with_their_descriptions(
    served: Served,
) -> None:
    """Only the two upload tools carry a description."""
    assert _descriptions(served.url, served.media_token) == {
        SELF_CHECK_TOOL: None,
        UPLOAD_CREATE_TOOL: UPLOAD_CREATE_DESCRIPTION,
        UPLOAD_DELETE_TOOL: UPLOAD_DELETE_DESCRIPTION,
        "other_attach": None,
    }


def test_create_s_url_starts_with_the_address_the_client_reached(
    served: Served,
) -> None:
    """The upload URL is built from the MCP request's own base URL."""
    result = _call(served.url, served.media_token, UPLOAD_CREATE_TOOL, {})

    content = result.structured_content
    assert content is not None
    base_url = served.url.removesuffix("mcp")
    assert content["url"].startswith(f"{base_url}uploads/{content['upload_id']}/")


def test_create_s_url_starts_with_the_configured_base_after_a_reload_sets_it(
    served: Served,
) -> None:
    """upload_base_url in the config in force replaces the request's base URL."""
    front = CONFIG.model_copy(
        update={"upload_base_url": "https://front.example.com/agent-proxy/"}
    )
    served.live.reload(lambda: Snapshot(config=front, manifests=MANIFESTS, warnings=()))

    result = _call(served.url, served.media_token, UPLOAD_CREATE_TOOL, {})

    content = result.structured_content
    assert content is not None
    prefix = f"https://front.example.com/agent-proxy/uploads/{content['upload_id']}/"
    assert re.fullmatch(re.escape(prefix) + "[A-Za-z0-9_-]{43}", content["url"])


def test_no_log_output_carries_a_token(
    served: Served,
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A token in the header and in the arguments reaches no log output.

    The fastmcp logger does not propagate, so caplog alone never sees its
    records; a handler on it collects them.
    """
    handler = CollectingHandler()
    fastmcp_logger = logging.getLogger("fastmcp")
    fastmcp_logger.addHandler(handler)
    try:
        _call(served.url, served.dev_token, "tools_echo", {"text": served.dev_token})
        with pytest.raises(ToolError):
            _call(
                served.url,
                served.dev_token,
                "other_status",
                {"text": served.dev_token},
            )
    finally:
        fastmcp_logger.removeHandler(handler)

    captured = capfd.readouterr()
    assert handler.messages
    assert not any(served.dev_token in message for message in handler.messages)
    assert served.dev_token not in captured.out
    assert served.dev_token not in captured.err
    assert served.dev_token not in caplog.text


@dataclass(frozen=True)
class Minted:
    upload_id: str
    secret: str
    url: str
    expires_at: str


@dataclass(frozen=True)
class Answer:
    status: int
    content_type: str
    body: bytes


def _mint(served: Served) -> Minted:
    """Create an upload of the media token through its MCP tool."""
    content = _call(served.url, served.media_token, UPLOAD_CREATE_TOOL, {})
    reply = content.structured_content
    assert reply is not None
    url = reply["url"]
    return Minted(reply["upload_id"], url.rsplit("/", 1)[1], url, reply["expires_at"])


def _upload_url(served: Served, upload_id: str, secret: str) -> str:
    return f"{served.url.removesuffix('mcp')}uploads/{upload_id}/{secret}"


def _connect(url: str) -> tuple[http.client.HTTPConnection, str]:
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(
        parts.hostname or "", parts.port, timeout=WAIT_SECONDS
    )
    return connection, parts.path


def _answer(connection: http.client.HTTPConnection) -> Answer:
    response = connection.getresponse()
    answer = Answer(
        response.status, response.headers.get_content_type(), response.read()
    )
    connection.close()
    return answer


def _put(url: str, body: bytes = FILE_BYTES) -> Answer:
    """PUT body to url with its Content-Length, and return the answer."""
    connection, path = _connect(url)
    connection.request("PUT", path, body=body)
    return _answer(connection)


def _refused(answer: Answer) -> str:
    """Return the refusal a plain-text refusal answer carries."""
    assert answer.content_type == "text/plain"
    text = answer.body.decode()
    assert text.startswith(REFUSAL_PREFIX)
    assert text.endswith("\n")
    return text.removeprefix(REFUSAL_PREFIX).removesuffix("\n")


class ChunkedPut:
    """A PUT to an upload URL whose chunked body the test sends piece by piece."""

    def __init__(self, url: str) -> None:
        """Send the request line and headers; no byte of the body yet."""
        self._connection, path = _connect(url)
        self._connection.putrequest("PUT", path)
        self._connection.putheader("Transfer-Encoding", "chunked")
        self._connection.endheaders()

    def send(self, chunk: bytes) -> None:
        """Send chunk as one chunk of the body."""
        self._connection.send(b"%x\r\n%s\r\n" % (len(chunk), chunk))

    def end(self) -> Answer:
        """End the body, and return the answer."""
        self._connection.send(b"0\r\n\r\n")
        return self.answer()

    def answer(self) -> Answer:
        """Return the answer, which may come before the body ends."""
        return _answer(self._connection)

    def cut_off(self) -> None:
        """Close the connection before the body ends."""
        self._connection.close()


def _put_lines(served: Served) -> list[dict[str, object]]:
    lines = (json.loads(line) for line in tail(served.audit_dir, 1000))
    return [line for line in lines if line["action"] == UPLOAD_PUT_ACTION]


def _parts(served: Served) -> list[Path]:
    return sorted(served.uploads.directory.glob("*.part-*"))


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {WAIT_SECONDS}s")
        time.sleep(0.01)


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Record each chunk a put has taken, once its write returns.

    The writer's file is buffered, so its size on disk cannot show a small
    chunk; and a put writes only after it holds its upload's slot.
    """
    chunks: list[bytes] = []
    write = UploadPut.write

    def recording(self: UploadPut, chunk: bytes) -> None:
        write(self, chunk)
        chunks.append(chunk)

    monkeypatch.setattr(UploadPut, "write", recording)
    return chunks


def _wait_for_written(written: list[bytes], body: bytes) -> None:
    """Wait until the puts have taken body."""
    _wait_until(lambda: b"".join(written) == body)


def _verified_line(
    upload_id: str, refusal: str | None, upload: object = None
) -> dict[str, object]:
    """Return the fields of a verified PUT's line that a test pins."""
    return {
        "token_name": "media-bot",
        "scope": "media",
        "arguments": {"upload_id": upload_id},
        "refusal": refusal,
        "upload": upload,
    }


def _pinned(line: Mapping[str, object]) -> dict[str, object]:
    keys = ("token_name", "scope", "arguments", "refusal", "upload")
    return {key: line[key] for key in keys}


def _tokenless_line(refusal: str) -> dict[str, object]:
    """Return the pinned fields of a PUT's line written before its secret verified."""
    return {
        "token_name": None,
        "scope": None,
        "arguments": None,
        "refusal": refusal,
        "upload": None,
    }


def test_a_put_stores_the_file_and_answers_201_with_its_size_and_digest(
    served: Served,
) -> None:
    """The answer and the line carry the size and SHA-256; the file resolves."""
    minted = _mint(served)
    digest = hashlib.sha256(FILE_BYTES).hexdigest()

    answer = _put(minted.url)

    assert answer.status == 201
    assert answer.content_type == "application/json"
    assert json.loads(answer.body) == {
        "upload_id": minted.upload_id,
        "bytes": len(FILE_BYTES),
        "sha256": digest,
        "expires_at": minted.expires_at,
    }
    path = served.uploads.resolve("media-bot", minted.upload_id)
    assert path.read_bytes() == FILE_BYTES
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(
        minted.upload_id,
        None,
        {"id": minted.upload_id, "bytes": len(FILE_BYTES), "sha256": digest},
    )
    assert _parts(served) == []


def _malformed_url(served: Served, minted: Minted) -> str:
    return _upload_url(served, "upl_short", minted.secret)


def _unknown_url(served: Served, minted: Minted) -> str:
    return _upload_url(served, "upl_" + "A" * 22, minted.secret)


def _wrong_secret_url(served: Served, minted: Minted) -> str:
    return _upload_url(served, minted.upload_id, "x" * 43)


def _deleted_url(served: Served, minted: Minted) -> str:
    served.uploads.delete("media-bot", minted.upload_id)
    return minted.url


def _expired_url(served: Served, minted: Minted) -> str:
    served.uploads_clock.shift = UPLOAD_LIFETIME
    return minted.url


@pytest.mark.parametrize(
    "unusable",
    [_malformed_url, _unknown_url, _wrong_secret_url, _deleted_url, _expired_url],
    ids=["malformed-id", "unknown-id", "wrong-secret", "deleted", "expired"],
)
def test_a_put_to_an_unusable_url_answers_404_with_one_fixed_body(
    served: Served, unusable: Callable[[Served, Minted], str]
) -> None:
    """Each case answers alike, audited as a PUT with no verified token."""
    url = unusable(served, _mint(served))

    answer = _put(url)

    assert answer.status == 404
    assert _refused(answer) == PUT_NOT_FOUND
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(PUT_NOT_FOUND)
    assert _parts(served) == []


def test_unverified_puts_inside_one_interval_write_one_line(
    served: Served,
) -> None:
    """Anyone who reaches the port can send one, so they share the throttle."""
    url = _wrong_secret_url(served, _mint(served))

    statuses = [_put(url).status for _ in range(3)]

    assert statuses == [404, 404, 404]
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(PUT_NOT_FOUND)


def test_an_unverified_put_whose_due_line_fails_answers_503_and_is_counted(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next unverified PUT's line counts the one that wrote none."""
    url = _wrong_secret_url(served, _mint(served))

    def fail(record: AuditRecord) -> None:
        raise AuditError("the audit log cannot take the line")

    with monkeypatch.context() as patch:
        patch.setattr(served.audit, "write", fail)
        failed = _put(url)
    counted = _put(url)

    assert failed.status == 503
    assert AUDIT_REFUSAL.fullmatch(_refused(failed))
    assert counted.status == 404
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(
        f"{PUT_NOT_FOUND}; 1 more calls with no verified token were refused since"
        " the last such line"
    )


def test_a_second_put_answers_409_audited_with_the_upload_s_token(
    served: Served,
) -> None:
    """The URL takes one file; the stored file stays as it was."""
    minted = _mint(served)
    _put(minted.url)

    answer = _put(minted.url, b"another file")

    assert answer.status == 409
    refusal = (
        f"upload {minted.upload_id!r} already holds a file; its URL takes one file"
    )
    assert _refused(answer) == refusal
    first, second = _put_lines(served)
    assert first["refusal"] is None
    assert _pinned(second) == _verified_line(minted.upload_id, refusal)
    path = served.uploads.resolve("media-bot", minted.upload_id)
    assert path.read_bytes() == FILE_BYTES


def test_a_declared_length_over_the_cap_answers_413_before_the_body(
    served: Served,
) -> None:
    """The refusal comes from the header alone, before any temporary file."""
    minted = _mint(served)
    connection, path = _connect(minted.url)
    connection.putrequest("PUT", path)
    connection.putheader("Content-Length", str(MAX_UPLOAD_BYTES + 1))
    connection.endheaders()

    answer = _answer(connection)

    assert answer.status == 413
    refusal = (
        f"the upload body of {MAX_UPLOAD_BYTES + 1} bytes passes the limit of"
        f" {MAX_UPLOAD_BYTES} bytes"
    )
    assert _refused(answer) == refusal
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(refusal)
    assert list(served.uploads.directory.iterdir()) == []


def test_a_body_that_passes_the_cap_answers_413_and_the_url_stays_usable(
    served: Served,
) -> None:
    """A body with no declared length is cut at the byte that passes the cap."""
    minted = _mint(served)
    put = ChunkedPut(minted.url)
    put.send(b"x" * MAX_UPLOAD_BYTES)
    put.send(b"y")

    answer = put.answer()

    assert answer.status == 413
    refusal = f"the upload body passes the limit of {MAX_UPLOAD_BYTES} bytes"
    assert _refused(answer) == refusal
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    assert list(served.uploads.directory.iterdir()) == []
    assert _put(minted.url).status == 201


def test_a_body_of_exactly_the_cap_is_stored(served: Served) -> None:
    """The cap is the largest body taken, not the first one refused."""
    minted = _mint(served)

    answer = _put(minted.url, b"x" * MAX_UPLOAD_BYTES)

    assert answer.status == 201
    assert json.loads(answer.body)["bytes"] == MAX_UPLOAD_BYTES


def test_a_put_while_uploads_are_off_answers_503(served: Served) -> None:
    """A reload that turns uploads off refuses a PUT to an upload made before it."""
    minted = _mint(served)
    served.live.reload(lambda: UPLOADS_OFF)

    answer = _put(minted.url)

    assert answer.status == 503
    assert _refused(answer) == "uploads are off in the config in force"
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line("uploads are off in the config in force")
    assert list(served.uploads.directory.iterdir()) == []


def _latch(audit: AuditWriter, monkeypatch: pytest.MonkeyPatch) -> None:
    """Latch audit by failing one write and its rollback, then restore os."""

    def fail(*args: object) -> int:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as patch:
        patch.setattr("agent_proxy.audit.os.write", fail)
        patch.setattr("agent_proxy.audit.os.ftruncate", fail)
        with pytest.raises(AuditError):
            audit.write(LATCH_RECORD)
    assert audit.available is False


def test_a_put_while_the_audit_log_is_unavailable_answers_503_with_no_line(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A latched writer refuses before the URL is checked; the upload stays empty."""
    minted = _mint(served)
    _latch(served.audit, monkeypatch)

    answer = _put(minted.url)

    assert answer.status == 503
    assert AUDIT_REFUSAL.fullmatch(_refused(answer))
    assert _put_lines(served) == []
    assert list(served.uploads.directory.iterdir()) == []


def test_a_stored_put_whose_line_cannot_be_written_answers_503(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is stored, as a create whose line fails leaves its upload."""
    minted = _mint(served)

    def fail(record: AuditRecord) -> None:
        raise AuditError("the audit log cannot take the line")

    monkeypatch.setattr(served.audit, "write", fail)

    answer = _put(minted.url)

    assert answer.status == 503
    assert AUDIT_REFUSAL.fullmatch(_refused(answer))
    path = served.uploads.resolve("media-bot", minted.upload_id)
    assert path.read_bytes() == FILE_BYTES


def test_a_put_while_another_put_to_the_upload_is_in_flight_answers_409(
    served: Served, written: list[bytes]
) -> None:
    """Only one body per upload is on disk at once; the first PUT still lands."""
    minted = _mint(served)
    first = ChunkedPut(minted.url)
    first.send(b"first")
    _wait_for_written(written, b"first")

    second = _put(minted.url, b"second")
    first_answer = first.end()

    assert second.status == 409
    refusal = f"upload {minted.upload_id!r} is taking a file from another PUT"
    assert _refused(second) == refusal
    assert first_answer.status == 201
    refused, stored = _put_lines(served)
    assert _pinned(refused) == _verified_line(minted.upload_id, refusal)
    assert stored["refusal"] is None
    path = served.uploads.resolve("media-bot", minted.upload_id)
    assert path.read_bytes() == b"first"


def test_a_put_whose_upload_is_deleted_mid_body_answers_404(
    served: Served, written: list[bytes]
) -> None:
    """The commit finds no live upload; the line keeps the upload's token."""
    minted = _mint(served)
    put = ChunkedPut(minted.url)
    put.send(b"part")
    _wait_for_written(written, b"part")
    served.uploads.delete("media-bot", minted.upload_id)

    answer = put.end()

    assert answer.status == 404
    assert _refused(answer) == PUT_NOT_FOUND
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(minted.upload_id, PUT_NOT_FOUND)
    assert list(served.uploads.directory.iterdir()) == []


def test_a_put_whose_upload_another_writer_filled_mid_body_answers_409(
    served: Served, written: list[bytes]
) -> None:
    """A writer the gateway did not start fills first; the commit keeps its file."""
    minted = _mint(served)
    put = ChunkedPut(minted.url)
    put.send(b"late")
    _wait_for_written(written, b"late")
    other = served.uploads.open_fill(minted.upload_id, minted.secret, 16)
    other.write(b"early")
    other.commit()

    answer = put.end()

    assert answer.status == 409
    refusal = (
        f"upload {minted.upload_id!r} already holds a file; its URL takes one file"
    )
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    path = served.uploads.resolve("media-bot", minted.upload_id)
    assert path.read_bytes() == b"early"
    assert _parts(served) == []


def test_a_put_the_client_cuts_off_frees_its_upload(
    served: Served, written: list[bytes]
) -> None:
    """The cut is audited, its temporary file goes, and the URL takes a new PUT."""
    minted = _mint(served)
    put = ChunkedPut(minted.url)
    put.send(b"cut")
    _wait_for_written(written, b"cut")

    put.cut_off()

    _wait_until(lambda: len(_put_lines(served)) == 1)
    [line] = _put_lines(served)
    refusal = "the request ended before its body did"
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    assert _parts(served) == []
    assert _put(minted.url).status == 201


def test_a_cut_off_put_whose_file_cannot_close_still_frees_its_upload(
    served: Served, written: list[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its body is discarded, so the failed flush loses nothing; the cut is audited."""
    minted = _mint(served)
    with monkeypatch.context() as patch:
        _on_a_full_disk(patch, writes=True)
        put = ChunkedPut(minted.url)
        put.send(b"cut")
        _wait_for_written(written, b"cut")

        put.cut_off()

        _wait_until(lambda: len(_put_lines(served)) == 1)
    [line] = _put_lines(served)
    refusal = "the request ended before its body did"
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    assert _parts(served) == []
    assert _put(minted.url).status == 201


def test_closing_a_put_that_has_not_ended_frees_its_upload_with_no_line(
    served: Served,
) -> None:
    """A request cut by cancellation ends its put this way."""
    minted = _mint(served)
    put = served.gateway.open_put(minted.upload_id, minted.secret, None)
    put.write(b"cut")

    put.close()

    assert _parts(served) == []
    assert _put_lines(served) == []
    assert _put(minted.url).status == 201


def test_closing_a_put_that_has_ended_keeps_the_next_put_s_slot(
    served: Served,
) -> None:
    """A put frees its upload once, so a later PUT stays the one in flight."""
    minted = _mint(served)
    ended = served.gateway.open_put(minted.upload_id, minted.secret, None)
    with pytest.raises(PutRefusedError):
        ended.write(b"x" * (MAX_UPLOAD_BYTES + 1))
    in_flight = served.gateway.open_put(minted.upload_id, minted.secret, None)

    ended.close()

    with pytest.raises(PutRefusedError) as caught:
        served.gateway.open_put(minted.upload_id, minted.secret, None)
    assert caught.value.status == 409
    in_flight.close()


def test_a_put_to_an_unreadable_upload_store_answers_500(served: Served) -> None:
    """A store that is not SQLite refuses with its fixed text, before verification."""
    minted = _mint(served)
    served.uploads_path.write_bytes(NOT_SQLITE)

    answer = _put(minted.url)

    assert answer.status == 500
    assert _refused(answer) == "the upload store could not be read or written"
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(
        "the upload store could not be read or written"
    )


class FullDiskFile:
    """A temporary upload file on a full disk: its close fails, and its writes may."""

    def __init__(self, file: BinaryIO, *, writes: bool) -> None:
        """Wrap file; each write fails unless writes is true."""
        self._file = file
        self._writes = writes

    def write(self, chunk: bytes) -> int:
        """Write chunk to the wrapped file, or fail as a full disk does."""
        if not self._writes:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return self._file.write(chunk)

    def close(self) -> None:
        """Close the wrapped file, then fail as a flush to a full disk does."""
        self._file.close()
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _on_a_full_disk(patch: pytest.MonkeyPatch, *, writes: bool) -> None:
    """Make each temporary upload file opened from now a FullDiskFile."""
    fdopen = os.fdopen
    patch.setattr(
        "agent_proxy.uploads.os.fdopen",
        lambda fd, mode: FullDiskFile(fdopen(fd, mode), writes=writes),
    )


def test_a_chunk_that_cannot_be_written_answers_500_and_frees_the_upload(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The temporary file goes, though its close fails too; a later PUT lands."""
    minted = _mint(served)

    with monkeypatch.context() as patch:
        _on_a_full_disk(patch, writes=False)
        answer = _put(minted.url)

    assert answer.status == 500
    refusal = "the upload store could not be read or written"
    assert _refused(answer) == refusal
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    assert _parts(served) == []
    assert _put(minted.url).status == 201


def test_a_commit_the_store_cannot_record_answers_500_and_frees_the_upload(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The temporary file goes, and a later PUT is not refused as in flight."""
    minted = _mint(served)

    def fail(*args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(served.uploads, "_fill", fail)
        answer = _put(minted.url)

    assert answer.status == 500
    refusal = "the upload store could not be read or written"
    assert _refused(answer) == refusal
    [line] = _put_lines(served)
    assert _pinned(line) == _verified_line(minted.upload_id, refusal)
    assert _parts(served) == []
    assert _put(minted.url).status == 201


def test_a_put_whose_upload_expires_as_its_secret_verifies_answers_404(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no owner left to audit it under, the PUT is refused as unverified."""
    minted = _mint(served)
    monkeypatch.setattr(served.uploads, "owner", lambda upload_id: None)

    answer = _put(minted.url)

    assert answer.status == 404
    assert _refused(answer) == PUT_NOT_FOUND
    [line] = _put_lines(served)
    assert _pinned(line) == _tokenless_line(PUT_NOT_FOUND)
    assert _parts(served) == []


def _access_line(path: str) -> str:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:50000", "PUT", path, "1.1", 201),
        None,
    )
    assert UploadSecretRedactor().filter(record) is True
    return record.getMessage()


def test_an_access_line_of_an_upload_path_shows_its_id_and_not_its_secret() -> None:
    """The secret is replaced by [redacted]; the rest of the line is unchanged."""
    upload_id = "upl_" + "a" * 22
    secret = "s3cret_-" + "b" * 35

    line = _access_line(f"/uploads/{upload_id}/{secret}")

    assert secret not in line
    assert line == (
        f'127.0.0.1:50000 - "PUT /uploads/{upload_id}/[redacted] HTTP/1.1" 201'
    )


def test_an_access_line_of_an_upload_path_with_a_query_keeps_the_query() -> None:
    """Only the secret segment changes when the path carries a query string."""
    line = _access_line("/uploads/upl_x/hunter2?a=1")

    assert "hunter2" not in line
    assert "/uploads/upl_x/[redacted]?a=1 " in line


def test_an_access_line_of_the_mcp_path_is_unchanged() -> None:
    """A path that is not the upload route passes through as is."""
    assert _access_line("/mcp") == '127.0.0.1:50000 - "PUT /mcp HTTP/1.1" 201'


def test_an_access_line_of_a_path_that_ends_in_the_upload_route_is_unchanged() -> None:
    """The redaction matches the route from the start of the path."""
    path = "/other/uploads/upl_x/hunter2"

    assert path in _access_line(path)

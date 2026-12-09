import errno
import json
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType

import pytest
from audit_faults import fail_next_write_after_half
from egress_fakes import RecordingEgress

from agent_proxy.audit import (
    ACTION_CAP_CHARACTERS,
    REFUSAL_CAP_CHARACTERS,
    AuditError,
    AuditRecord,
    AuditWriter,
    tail,
)
from agent_proxy.auth import TokenStore
from agent_proxy.config import Grant, InstanceConfig
from agent_proxy.credentials import unset_message
from agent_proxy.egress import Allowlist, cage_network
from agent_proxy.errors import ProxyError
from agent_proxy.mcp import (
    REFUSAL_PREFIX,
    TOKENLESS_LINE_INTERVAL,
    UPLOAD_CREATE_DESCRIPTION,
    UPLOAD_CREATE_INPUT_SCHEMA,
    UPLOAD_CREATE_TOOL,
    UPLOAD_DELETE_DESCRIPTION,
    UPLOAD_DELETE_INPUT_SCHEMA,
    UPLOAD_DELETE_TOOL,
    CallGateway,
    CallRefusedError,
    ToolSpec,
)
from agent_proxy.plugins import parse_manifest
from agent_proxy.providers import ProvisionError
from agent_proxy.reload import LiveConfig, Snapshot
from agent_proxy.results import CALL_ID_PATTERN, OverflowWriteError
from agent_proxy.runner import (
    CageCall,
    CageFailedError,
    CageStartError,
    CageTimeoutError,
    CredentialError,
    InputError,
    Outcome,
)
from agent_proxy.selfcheck import (
    SELF_CHECK_INPUT_SCHEMA,
    SELF_CHECK_TOOL,
    CheckEntry,
    CheckReport,
)
from agent_proxy.uploads import UPLOAD_ID_PATTERN, UPLOAD_LIFETIME, UploadStore

MINTED_AT = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
LATER = MINTED_AT + timedelta(minutes=5)
AGENT_TREE = "/srv/agents/alpha"
OVERFLOW_DIR = f"{AGENT_TREE}/overflow"
MAX_CAGES = 3
TOOLS_IMAGE = "ghcr.io/example/tools@sha256:" + "a" * 64
OTHER_IMAGE = "ghcr.io/example/other@sha256:" + "b" * 64
UNKNOWN_TOKEN = "apx_" + "x" * 43
ECHO_ARGUMENTS = {"text": "hello"}
TOKEN_REFUSAL = "the bearer token is missing, unknown, revoked, or expired"
TOKEN_STORE_REFUSAL = "the token store could not be read"
AUDIT_REFUSAL = re.compile(
    r"the audit log could not record call [0-9a-f]{32}, so its result is withheld"
)
NOT_SQLITE = b"this file is not a SQLite database\n" * 8
METADATA_CIDR = "169.254.169.254/32"
BASE_URL = "http://proxy.test:8080/"
MAX_LIVE_UPLOADS = 2
UPLOAD_STORE_REFUSAL = "the upload store could not be read or written"
UNKNOWN_UPLOAD = "upl_" + "Z" * 22

TOOLS_MANIFEST = parse_manifest(
    json.dumps(
        {
            "actions": {
                "echo": {
                    "kind": "command",
                    "input_schema": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                        "additionalProperties": False,
                    },
                    "credentials": [],
                    "timeout": "10s",
                    "argv": ["echo"],
                    "parameters": [{"name": "text", "as": "positional"}],
                    "passthrough_args": False,
                },
                "count_bytes": {
                    "kind": "script",
                    "input_schema": {"type": "object"},
                    "credentials": [],
                    "timeout": "10s",
                    "executable": "/plugin/count-bytes",
                    "output_schema": {"type": "object"},
                },
                "attach": {
                    "kind": "script",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "file": {"type": "string"},
                            "title": {"type": "string"},
                        },
                    },
                    "credentials": [],
                    "timeout": "10s",
                    "executable": "/plugin/attach",
                    "output_schema": {"type": "object"},
                    "upload_inputs": ["file"],
                },
            }
        }
    ).encode()
)


def _grant(domains: list[str], cidrs: list[str] | None = None) -> dict[str, object]:
    return {"roots": [], "domains": domains, "cidrs": cidrs or [], "credentials": {}}


CONFIG = InstanceConfig.model_validate(
    {
        "agent_tree": AGENT_TREE,
        "overflow_dir": OVERFLOW_DIR,
        "max_cages": MAX_CAGES,
        "uploads_enabled": True,
        "max_upload_size": "2m",
        "max_live_uploads": MAX_LIVE_UPLOADS,
        "plugins": {"tools": TOOLS_IMAGE, "other": OTHER_IMAGE},
        "scopes": {
            "dev": {
                "grants": {
                    "tools.echo": _grant(["example.com"]),
                    "tools.count_bytes": _grant([]),
                }
            },
            "ops": {
                "grants": {
                    "other.echo": _grant([]),
                    "other.count_bytes": _grant([], [METADATA_CIDR]),
                    "other.attach": _grant([]),
                }
            },
        },
    }
)
MANIFESTS = MappingProxyType({"tools": TOOLS_MANIFEST, "other": TOOLS_MANIFEST})
SNAPSHOT = Snapshot(config=CONFIG, manifests=MANIFESTS, warnings=())
UPLOADS_OFF = Snapshot(
    config=CONFIG.model_copy(update={"uploads_enabled": False}),
    manifests=MANIFESTS,
    warnings=(),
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
LATCH_RECORD = AuditRecord(
    timestamp=MINTED_AT,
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
CHECKS = (
    CheckEntry(
        check="credential",
        subject="api-token",
        ok=False,
        detail=unset_message("api-token"),
    ),
    CheckEntry(
        check="overflow_dir",
        subject=OVERFLOW_DIR,
        ok=True,
        detail="the instance can create a file in it",
    ),
)
SELF_CHECK_SPEC = ToolSpec(SELF_CHECK_TOOL, SELF_CHECK_INPUT_SCHEMA)


class Clock:
    """A settable clock the store and the gateway read."""

    def __init__(self, moment: datetime) -> None:
        """Start the clock at moment."""
        self.moment = moment

    def __call__(self) -> datetime:
        """Return the current moment."""
        return self.moment


class FakeRunner:
    """A cage runner that records each call and the use held while it runs."""

    def __init__(self, live: LiveConfig) -> None:
        """Return ECHO_OUTCOME until result is changed."""
        self.result: Outcome | ProxyError = ECHO_OUTCOME
        self.calls: list[CageCall] = []
        self.held: list[tuple[Snapshot, int]] = []
        self._live = live

    def run(self, call: CageCall) -> Outcome:
        """Record call and the snapshot in use, then return or raise result."""
        self.calls.append(call)
        current = self._live.current
        self.held.append((current, self._live._uses[id(current)].count))
        if isinstance(self.result, ProxyError):
            raise self.result
        return self.result


class FakeProvided:
    """Provided credentials that record each resolve and the use held during it."""

    def __init__(self, live: LiveConfig) -> None:
        """Resolve to no value until result is changed."""
        self.result: dict[str, str] | ProvisionError = {}
        self.resolves: list[tuple[Snapshot, Grant, int]] = []
        self._live = live

    def resolve(self, snapshot: Snapshot, grant: Grant) -> dict[str, str]:
        """Record the resolve and the snapshot's use count, then return or raise."""
        self.resolves.append((snapshot, grant, self._live._uses[id(snapshot)].count))
        if isinstance(self.result, ProvisionError):
            raise self.result
        return self.result


class FakeSelfCheck:
    """A self-check that records each run and the use held while it runs."""

    def __init__(self, live: LiveConfig) -> None:
        """Report CHECKS for every scope it runs."""
        self.runs: list[tuple[Snapshot, str, int]] = []
        self._live = live

    def run(self, snapshot: Snapshot, scope_name: str) -> CheckReport:
        """Record the run and the snapshot's use count, then return a report."""
        self.runs.append((snapshot, scope_name, self._live._uses[id(snapshot)].count))
        return CheckReport(scope=scope_name, checks=CHECKS)


@dataclass
class Harness:
    gateway: CallGateway
    runner: FakeRunner
    provided: FakeProvided
    self_check: FakeSelfCheck
    store: TokenStore
    clock: Clock
    live: LiveConfig
    audit: AuditWriter
    audit_dir: Path
    tokens_path: Path
    token: str
    uploads: UploadStore
    uploads_path: Path


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    """Return a gateway over real stores in tmp_path, a dev token, and a fake runner."""
    clock = Clock(MINTED_AT)
    tokens_path = tmp_path / "tokens.db"
    store = TokenStore(tokens_path, now=clock)
    audit_dir = tmp_path / "audit"
    audit = AuditWriter(audit_dir)
    uploads = UploadStore(tmp_path, clock)
    live = LiveConfig(SNAPSHOT, RecordingEgress())
    runner = FakeRunner(live)
    provided = FakeProvided(live)
    self_check = FakeSelfCheck(live)
    return Harness(
        gateway=CallGateway(
            store, live, runner, provided, self_check, audit, uploads, clock
        ),
        runner=runner,
        provided=provided,
        self_check=self_check,
        store=store,
        clock=clock,
        live=live,
        audit=audit,
        audit_dir=audit_dir,
        tokens_path=tokens_path,
        token=store.mint("ci-bot", "dev", None),
        uploads=uploads,
        uploads_path=tmp_path / "uploads.sqlite3",
    )


def _bearer(token: str) -> str:
    return f"Bearer {token}"


def _audit_lines(harness: Harness) -> list[dict[str, object]]:
    return [json.loads(line) for line in tail(harness.audit_dir, 1000)]


def _last_used(harness: Harness) -> datetime | None:
    [record] = [r for r in harness.store.records() if r.name == "ci-bot"]
    return record.last_used_at


def _refusal(
    harness: Harness,
    authorization: str | None,
    tool: str = "tools_echo",
) -> str:
    with pytest.raises(CallRefusedError) as caught:
        harness.gateway.call(authorization, tool, ECHO_ARGUMENTS, BASE_URL)
    return str(caught.value)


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


def _missing(harness: Harness) -> str | None:
    return None


def _not_bearer(harness: Harness) -> str | None:
    return f"Basic {harness.token}"


def _two_spaces(harness: Harness) -> str | None:
    return f"Bearer  {harness.token}"


def _unknown(harness: Harness) -> str | None:
    return _bearer(UNKNOWN_TOKEN)


def _revoked(harness: Harness) -> str | None:
    harness.store.revoke("ci-bot")
    return _bearer(harness.token)


def _expired(harness: Harness) -> str | None:
    token = harness.store.mint("short-bot", "dev", timedelta(minutes=1))
    harness.clock.moment = MINTED_AT + timedelta(minutes=2)
    return _bearer(token)


BAD_AUTHORIZATIONS = [
    pytest.param(_missing, id="missing"),
    pytest.param(_not_bearer, id="not-bearer"),
    pytest.param(_two_spaces, id="two-spaces"),
    pytest.param(_unknown, id="unknown"),
    pytest.param(_revoked, id="revoked"),
    pytest.param(_expired, id="expired"),
]
MakeAuthorization = Callable[[Harness], str | None]


def test_the_refusal_prefix_is_fixed() -> None:
    """A client sees each refusal after this prefix."""
    assert REFUSAL_PREFIX == "agent-proxy refused: "


def test_a_refusal_is_a_proxy_error() -> None:
    """CallRefusedError subclasses ProxyError."""
    assert issubclass(CallRefusedError, ProxyError)


def test_the_listing_holds_the_scopes_grants_sorted_with_their_schemas(
    harness: Harness,
) -> None:
    """Each grant lists as plugin_action with its schema, beside the self-check."""
    listed = harness.gateway.list_tools(_bearer(harness.token))

    assert listed == [
        SELF_CHECK_SPEC,
        ToolSpec(
            "tools_count_bytes", TOOLS_MANIFEST.actions["count_bytes"].input_schema
        ),
        ToolSpec("tools_echo", TOOLS_MANIFEST.actions["echo"].input_schema),
    ]


@pytest.mark.parametrize("scheme", ["bearer", "BEARER", "bEaReR"])
def test_the_bearer_scheme_is_matched_case_insensitively(
    harness: Harness, scheme: str
) -> None:
    """The scheme's case does not matter."""
    listed = harness.gateway.list_tools(f"{scheme} {harness.token}")

    assert [spec.name for spec in listed] == [
        SELF_CHECK_TOOL,
        "tools_count_bytes",
        "tools_echo",
    ]


@pytest.mark.parametrize("make_authorization", BAD_AUTHORIZATIONS)
def test_the_listing_is_empty_for_a_token_that_does_not_authenticate(
    harness: Harness, make_authorization: MakeAuthorization
) -> None:
    """A missing, malformed, unknown, revoked, or expired token lists nothing."""
    assert harness.gateway.list_tools(make_authorization(harness)) == []


def test_the_listing_is_the_self_check_alone_for_a_scope_the_config_does_not_define(
    harness: Harness,
) -> None:
    """A token whose scope the snapshot lacks lists the self-check tool alone."""
    token = harness.store.mint("ghost-bot", "ghost", None)

    assert harness.gateway.list_tools(_bearer(token)) == [SELF_CHECK_SPEC]


def test_the_listing_is_empty_when_the_token_store_cannot_be_read(
    harness: Harness,
) -> None:
    """A store file overwritten with bytes that are not SQLite lists nothing."""
    harness.tokens_path.write_bytes(NOT_SQLITE)

    assert harness.gateway.list_tools(_bearer(harness.token)) == []


def test_the_listing_leaves_last_used_at_unset(harness: Harness) -> None:
    """Listing verifies the token and never records its use."""
    harness.gateway.list_tools(_bearer(harness.token))

    assert _last_used(harness) is None


def test_the_listing_writes_no_audit_line(harness: Harness) -> None:
    """Only a call writes an audit line."""
    harness.gateway.list_tools(_bearer(harness.token))

    assert _audit_lines(harness) == []


@pytest.mark.parametrize("make_authorization", BAD_AUTHORIZATIONS)
def test_a_token_that_does_not_authenticate_is_refused(
    harness: Harness, make_authorization: MakeAuthorization
) -> None:
    """Every token that does not authenticate gets the one token refusal."""
    assert _refusal(harness, make_authorization(harness)) == TOKEN_REFUSAL
    assert harness.runner.calls == []


def test_a_token_store_that_cannot_be_read_is_refused(harness: Harness) -> None:
    """The refusal is fixed and never names the store's file."""
    harness.tokens_path.write_bytes(NOT_SQLITE)

    assert _refusal(harness, _bearer(harness.token)) == TOKEN_STORE_REFUSAL
    assert harness.runner.calls == []


def test_a_scope_the_config_does_not_define_is_refused(harness: Harness) -> None:
    """The refusal names the scope."""
    token = harness.store.mint("ghost-bot", "ghost", None)

    assert _refusal(harness, _bearer(token)) == (
        "scope 'ghost' is not defined in the config in force"
    )
    assert harness.runner.calls == []


@pytest.mark.parametrize(
    "tool",
    [
        pytest.param("echo", id="no-underscore"),
        pytest.param("ghost_echo", id="unknown-plugin"),
        pytest.param("tools_nope", id="undeclared-action"),
        pytest.param("other_echo", id="not-granted"),
    ],
)
def test_a_tool_that_names_no_grant_of_the_scope_is_refused(
    harness: Harness, tool: str
) -> None:
    """The refusal names the tool and the scope."""
    assert _refusal(harness, _bearer(harness.token), tool) == (
        f"tool {tool!r} is not granted to scope 'dev'"
    )
    assert harness.runner.calls == []


@pytest.mark.parametrize(
    "error",
    [
        CageTimeoutError(
            "action 'echo' did not finish within its timeout of 10 seconds"
        ),
        InputError("$.text: 3 is not of type 'string'"),
    ],
)
def test_a_runner_refusal_surfaces_its_own_text(
    harness: Harness, error: ProxyError
) -> None:
    """Any other ProxyError is refused with its own text."""
    harness.runner.result = error

    assert _refusal(harness, _bearer(harness.token)) == str(error)


def test_a_granted_call_returns_the_outcomes_content(harness: Harness) -> None:
    """The reply is the outcome's content."""
    reply = harness.gateway.call(
        _bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL
    )

    assert reply == ECHO_OUTCOME.content


def test_a_granted_call_gives_the_runner_its_cage_call(harness: Harness) -> None:
    """The cage call carries the ID, image, action, grant, network, and limits."""
    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    [call] = harness.runner.calls
    assert re.fullmatch(CALL_ID_PATTERN, call.call_id)
    assert call.image == TOOLS_IMAGE
    assert call.action == TOOLS_MANIFEST.actions["echo"]
    assert call.grant == CONFIG.scopes["dev"].grants["tools.echo"]
    assert call.arguments == ECHO_ARGUMENTS
    assert call.network == cage_network(Allowlist.of(["example.com"]))
    assert call.overflow_dir == OVERFLOW_DIR
    assert call.max_cages == MAX_CAGES
    assert call.uploads == {}


def test_a_tool_name_splits_at_its_first_underscore(harness: Harness) -> None:
    """tools_count_bytes is plugin tools and action count_bytes."""
    harness.gateway.call(_bearer(harness.token), "tools_count_bytes", {}, BASE_URL)

    [call] = harness.runner.calls
    assert call.action == TOOLS_MANIFEST.actions["count_bytes"]


def test_a_grant_with_an_empty_allowlist_joins_the_network_with_no_proxy(
    harness: Harness,
) -> None:
    """A grant with no domains and no CIDRs gives its cage call the empty network."""
    harness.gateway.call(_bearer(harness.token), "tools_count_bytes", {}, BASE_URL)

    [call] = harness.runner.calls
    assert call.network == cage_network(Allowlist.of([]))


def test_a_granted_call_joins_the_network_of_its_grant_s_cidrs(
    harness: Harness,
) -> None:
    """A grant's CIDRs reach its cage call's network, with no domains beside them."""
    token = harness.store.mint("ops-bot", "ops", None)

    harness.gateway.call(_bearer(token), "other_count_bytes", {}, BASE_URL)

    [call] = harness.runner.calls
    assert call.network == cage_network(Allowlist.of([], [METADATA_CIDR]))


def test_a_granted_call_sets_last_used_at(harness: Harness) -> None:
    """The call records the token's use at the clock's time."""
    harness.clock.moment = LATER

    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    assert _last_used(harness) == LATER


def test_a_refused_call_still_sets_last_used_at(harness: Harness) -> None:
    """Every call authenticates, a refused call included."""
    harness.clock.moment = LATER

    _refusal(harness, _bearer(harness.token), "other_echo")

    assert _last_used(harness) == LATER


def test_a_failed_script_returns_its_content_as_a_normal_reply(
    harness: Harness,
) -> None:
    """A failed script's reply is its command-shaped content, not a refusal."""
    harness.runner.result = FAILED_SCRIPT

    reply = harness.gateway.call(
        _bearer(harness.token), "tools_count_bytes", {}, BASE_URL
    )

    assert reply == FAILED_SCRIPT.content


def test_the_runner_runs_while_the_snapshot_is_in_use(harness: Harness) -> None:
    """The call holds live.use() around run and releases it afterwards."""
    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    [(snapshot, count)] = harness.runner.held
    assert snapshot is SNAPSHOT
    assert count == 1
    assert harness.live._uses == {}


def test_every_call_writes_one_audit_line(harness: Harness) -> None:
    """Granted and refused calls each write exactly one line."""
    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)
    _refusal(harness, _bearer(harness.token), "other_echo")
    _refusal(harness, _bearer(UNKNOWN_TOKEN))

    assert len(_audit_lines(harness)) == 3


def test_a_granted_calls_audit_line(harness: Harness) -> None:
    """The line holds the call's start, token, tool, arguments, and outcome."""
    harness.clock.moment = LATER

    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    assert _audit_lines(harness) == [
        {
            "timestamp": LATER.isoformat(),
            "call_id": harness.runner.calls[0].call_id,
            "token_name": "ci-bot",
            "scope": "dev",
            "action": "tools_echo",
            "arguments": ECHO_ARGUMENTS,
            "arguments_cut": None,
            "exit_code": 0,
            "duration_ms": 42,
            "stdout_bytes": 6,
            "stderr_bytes": 0,
            "truncated": False,
            "refusal": None,
            "credential": None,
            "upload": None,
        }
    ]


def test_a_bad_tokens_audit_line_has_no_token_fields_and_no_arguments(
    harness: Harness,
) -> None:
    """A token that does not authenticate leaves the token and argument fields None."""
    _refusal(harness, _bearer(UNKNOWN_TOKEN))

    [line] = _audit_lines(harness)
    duration_ms = line.pop("duration_ms")
    call_id = line.pop("call_id")
    assert isinstance(duration_ms, int)
    assert duration_ms >= 0
    assert isinstance(call_id, str)
    assert re.fullmatch(CALL_ID_PATTERN, call_id)
    assert line == {
        "timestamp": MINTED_AT.isoformat(),
        "token_name": None,
        "scope": None,
        "action": "tools_echo",
        "arguments": None,
        "arguments_cut": None,
        "exit_code": None,
        "stdout_bytes": None,
        "stderr_bytes": None,
        "truncated": False,
        "refusal": TOKEN_REFUSAL,
        "credential": None,
        "upload": None,
    }


def test_a_refusal_after_authentication_names_the_token_in_its_line(
    harness: Harness,
) -> None:
    """A refusal past authentication records the token and the message."""
    _refusal(harness, _bearer(harness.token), "other_echo")

    [line] = _audit_lines(harness)
    assert line["token_name"] == "ci-bot"
    assert line["scope"] == "dev"
    assert line["exit_code"] is None
    assert line["refusal"] == "tool 'other_echo' is not granted to scope 'dev'"


def test_a_runner_refusals_line_carries_the_cage_calls_id(harness: Harness) -> None:
    """The runner, the refusal, and the line share one call ID."""
    error = CageTimeoutError("action 'echo' did not finish within its timeout")
    harness.runner.result = error

    _refusal(harness, _bearer(harness.token))

    [line] = _audit_lines(harness)
    assert line["call_id"] == harness.runner.calls[0].call_id
    assert line["refusal"] == str(error)
    assert line["exit_code"] is None
    assert line["stdout_bytes"] is None
    assert line["stderr_bytes"] is None
    assert line["truncated"] is False


def test_an_unset_credential_is_refused_by_name_and_audited(
    harness: Harness,
) -> None:
    """The client and the one audit line both get the unset-credential text."""
    harness.runner.result = CredentialError(unset_message("api-token"))

    assert _refusal(harness, _bearer(harness.token)) == unset_message("api-token")

    [line] = _audit_lines(harness)
    assert line["refusal"] == unset_message("api-token")


PROVISION_FAILURE = (
    "provided credential 'app-token' has no unexpired value: provider"
    " 'tools.issue' failed: it exited 4, stderr 'boom\\n'"
)


def test_the_provided_values_resolve_for_the_calls_grant_while_in_use(
    harness: Harness,
) -> None:
    """The grant's provided values resolve once, on the snapshot the call holds."""
    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    assert harness.provided.resolves == [
        (SNAPSHOT, CONFIG.scopes["dev"].grants["tools.echo"], 1)
    ]


def test_the_cage_call_carries_the_resolved_values(harness: Harness) -> None:
    """The runner gets the resolved map as the cage call's provided values."""
    harness.provided.result = {"app-token": "ghs_value"}

    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    [call] = harness.runner.calls
    assert call.provided == {"app-token": "ghs_value"}


def test_a_refused_tool_resolves_no_provided_value(harness: Harness) -> None:
    """A tool the scope does not grant is refused before any provider runs."""
    _refusal(harness, _bearer(harness.token), "other_echo")

    assert harness.provided.resolves == []


def test_a_provision_error_refuses_the_call_before_its_cage(
    harness: Harness,
) -> None:
    """The caller gets the provider's failure; no cage of the call runs."""
    harness.provided.result = ProvisionError(PROVISION_FAILURE)

    assert _refusal(harness, _bearer(harness.token)) == PROVISION_FAILURE
    assert harness.runner.calls == []


def test_a_provision_errors_line_is_a_refusal_of_the_call(harness: Harness) -> None:
    """The call's one line holds the failure as its refusal and no outcome."""
    harness.provided.result = ProvisionError(PROVISION_FAILURE)

    _refusal(harness, _bearer(harness.token))

    [line] = _audit_lines(harness)
    assert line["token_name"] == "ci-bot"
    assert line["action"] == "tools_echo"
    assert line["refusal"] == PROVISION_FAILURE
    assert line["exit_code"] is None
    assert line["credential"] is None


def test_a_failed_audit_write_of_a_provision_refusal_is_plain(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider failure comes before the call's cage, so it never says it ran."""
    harness.provided.result = ProvisionError(PROVISION_FAILURE)
    fail_next_write_after_half(monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(_refusal(harness, _bearer(harness.token)))


def test_a_failed_audit_write_withholds_the_result_and_the_next_call_succeeds(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed call is refused and absent from the log; the next one lands."""
    fail_next_write_after_half(monkeypatch)
    bearer = _bearer(harness.token)

    with pytest.raises(CallRefusedError) as caught:
        harness.gateway.call(bearer, "tools_echo", ECHO_ARGUMENTS, BASE_URL)
    first_id = harness.runner.calls[0].call_id
    assert str(caught.value) == (
        "the action ran and may have taken effect, but the audit log could not"
        f" record call {first_id}, so its result is withheld; check what it"
        " changed before a retry"
    )

    reply = harness.gateway.call(bearer, "tools_echo", ECHO_ARGUMENTS, BASE_URL)

    assert reply == ECHO_OUTCOME.content
    second_id = harness.runner.calls[1].call_id
    log = (harness.audit_dir / "audit.log").read_text(encoding="utf-8")
    lines = [json.loads(line) for line in log.splitlines()]
    assert [line["call_id"] for line in lines] == [second_id]
    assert first_id not in log


def test_a_failed_audit_write_replaces_a_refusal(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused call whose line fails gets the audit refusal instead."""
    fail_next_write_after_half(monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(_refusal(harness, _bearer(UNKNOWN_TOKEN)))


def test_a_failed_audit_write_replaces_a_refusal_past_authentication(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call refused before any cage ran keeps the plain audit refusal."""
    fail_next_write_after_half(monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(
        _refusal(harness, _bearer(harness.token), "other_echo")
    )


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(InputError("$.text: 3 is not of type 'string'"), id="input"),
        pytest.param(CredentialError(unset_message("api-token")), id="credential"),
        pytest.param(CageStartError("the cage cannot be started"), id="start"),
    ],
)
def test_a_failed_audit_write_of_a_refusal_before_the_cage_ran_is_plain(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, error: ProxyError
) -> None:
    """A runner refusal that comes before the action runs keeps the plain text."""
    harness.runner.result = error
    fail_next_write_after_half(monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(_refusal(harness, _bearer(harness.token)))


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            CageTimeoutError("action 'echo' did not finish within its timeout"),
            id="timeout",
        ),
        pytest.param(CageFailedError("action 'echo': the cage failed"), id="failed"),
        pytest.param(
            OverflowWriteError("the overflow file cannot be written"), id="overflow"
        ),
    ],
)
def test_a_failed_audit_write_of_a_refusal_after_the_cage_ran_says_it_ran(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, error: ProxyError
) -> None:
    """A cage that started and then failed may have acted, and the refusal says so."""
    harness.runner.result = error
    fail_next_write_after_half(monkeypatch)

    refusal = _refusal(harness, _bearer(harness.token))

    call_id = harness.runner.calls[0].call_id
    assert refusal == (
        "the action ran and may have taken effect, but the audit log could not"
        f" record call {call_id}, so its result is withheld; check what it"
        " changed before a retry"
    )


def test_a_long_refusal_reaches_the_caller_whole_and_the_line_cut(
    harness: Harness,
) -> None:
    """The cap applies to the line alone; the caller gets every character."""
    error = InputError("$.text: " + "x" * (REFUSAL_CAP_CHARACTERS + 100))
    harness.runner.result = error

    assert _refusal(harness, _bearer(harness.token)) == str(error)

    [line] = _audit_lines(harness)
    assert line["refusal"] == str(error)[:REFUSAL_CAP_CHARACTERS] + " [cut]"


def test_a_long_tool_name_is_cut_in_its_line(harness: Harness) -> None:
    """A tool name the caller chose is cut to its cap in the line."""
    tool = "tools_" + "z" * ACTION_CAP_CHARACTERS

    _refusal(harness, _bearer(harness.token), tool)

    [line] = _audit_lines(harness)
    assert line["action"] == tool[:ACTION_CAP_CHARACTERS] + " [cut]"


def test_the_tokenless_line_interval_is_sixty_seconds() -> None:
    """At most one line each minute is written for calls with no verified token."""
    assert timedelta(seconds=60) == TOKENLESS_LINE_INTERVAL


def _tokenless_refusals(harness: Harness, count: int) -> list[str]:
    return [_refusal(harness, _bearer(UNKNOWN_TOKEN)) for _ in range(count)]


def test_tokenless_calls_inside_one_interval_write_one_line(
    harness: Harness,
) -> None:
    """A hundred calls at one moment are each refused, and one line is written."""
    refusals = _tokenless_refusals(harness, 100)

    assert refusals == [TOKEN_REFUSAL] * 100
    [line] = _audit_lines(harness)
    assert line["refusal"] == TOKEN_REFUSAL


def test_the_first_tokenless_line_after_the_interval_counts_the_unwritten(
    harness: Harness,
) -> None:
    """Once the interval has passed, the next line counts the calls with no line."""
    _tokenless_refusals(harness, 100)
    harness.clock.moment = MINTED_AT + TOKENLESS_LINE_INTERVAL

    assert _refusal(harness, _bearer(UNKNOWN_TOKEN)) == TOKEN_REFUSAL

    first, second = _audit_lines(harness)
    assert first["refusal"] == TOKEN_REFUSAL
    assert second["refusal"] == (
        f"{TOKEN_REFUSAL}; 99 more calls with no verified token were refused"
        " since the last such line"
    )


def test_a_tokenless_call_just_inside_the_interval_writes_no_line(
    harness: Harness,
) -> None:
    """A call a microsecond before the interval ends is counted, not written."""
    _tokenless_refusals(harness, 1)
    harness.clock.moment = (
        MINTED_AT + TOKENLESS_LINE_INTERVAL - timedelta(microseconds=1)
    )

    _tokenless_refusals(harness, 1)

    assert len(_audit_lines(harness)) == 1


def test_the_count_restarts_after_each_tokenless_line(harness: Harness) -> None:
    """A line with no call unwritten before it carries the refusal alone."""
    _tokenless_refusals(harness, 3)
    harness.clock.moment = MINTED_AT + TOKENLESS_LINE_INTERVAL
    _tokenless_refusals(harness, 1)
    harness.clock.moment = MINTED_AT + 2 * TOKENLESS_LINE_INTERVAL

    _tokenless_refusals(harness, 1)

    assert [line["refusal"] for line in _audit_lines(harness)] == [
        TOKEN_REFUSAL,
        f"{TOKEN_REFUSAL}; 2 more calls with no verified token were refused"
        " since the last such line",
        TOKEN_REFUSAL,
    ]


def test_an_unreadable_token_store_shares_the_tokenless_interval(
    harness: Harness,
) -> None:
    """A store refusal inside the interval of an unknown-token line writes none."""
    _tokenless_refusals(harness, 1)
    harness.tokens_path.write_bytes(NOT_SQLITE)

    assert _refusal(harness, _bearer(harness.token)) == TOKEN_STORE_REFUSAL

    [line] = _audit_lines(harness)
    assert line["refusal"] == TOKEN_REFUSAL


def test_a_verified_call_is_audited_inside_the_tokenless_interval(
    harness: Harness,
) -> None:
    """The interval holds back tokenless lines only."""
    _tokenless_refusals(harness, 1)

    harness.gateway.call(_bearer(harness.token), "tools_echo", ECHO_ARGUMENTS, BASE_URL)
    _refusal(harness, _bearer(harness.token), "other_echo")

    assert [line["token_name"] for line in _audit_lines(harness)] == [
        None,
        "ci-bot",
        "ci-bot",
    ]


def test_a_failed_tokenless_line_is_counted_and_the_next_call_writes(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tokenless line that fails leaves the interval open and counts its call."""
    fail_next_write_after_half(monkeypatch)
    assert AUDIT_REFUSAL.fullmatch(_refusal(harness, _bearer(UNKNOWN_TOKEN)))

    assert _refusal(harness, _bearer(UNKNOWN_TOKEN)) == TOKEN_REFUSAL

    [line] = _audit_lines(harness)
    assert line["refusal"] == (
        f"{TOKEN_REFUSAL}; 1 more calls with no verified token were refused"
        " since the last such line"
    )


def test_concurrent_tokenless_calls_inside_one_interval_write_one_line(
    harness: Harness,
) -> None:
    """Eight threads of twenty-five calls write one line, and the next counts 199."""
    refusals: list[str] = []
    lock = threading.Lock()

    def refuse_twenty_five() -> None:
        for _ in range(25):
            refusal = _refusal(harness, _bearer(UNKNOWN_TOKEN))
            with lock:
                refusals.append(refusal)

    threads = [threading.Thread(target=refuse_twenty_five) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    harness.clock.moment = MINTED_AT + TOKENLESS_LINE_INTERVAL
    _tokenless_refusals(harness, 1)

    assert refusals == [TOKEN_REFUSAL] * 200
    assert [line["refusal"] for line in _audit_lines(harness)] == [
        TOKEN_REFUSAL,
        f"{TOKEN_REFUSAL}; 199 more calls with no verified token were refused"
        " since the last such line",
    ]


def test_a_latched_writer_refuses_before_authenticating(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A latched writer refuses at once: no use recorded, no cage, no line."""
    _latch(harness.audit, monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(_refusal(harness, _bearer(harness.token)))
    assert _last_used(harness) is None
    assert harness.runner.calls == []
    assert _audit_lines(harness) == []


def _self_check_refusal(
    harness: Harness,
    authorization: str | None,
    arguments: dict[str, object] | None = None,
) -> str:
    with pytest.raises(CallRefusedError) as caught:
        harness.gateway.call(authorization, SELF_CHECK_TOOL, arguments or {}, BASE_URL)
    return str(caught.value)


def test_the_self_check_returns_the_scopes_report(harness: Harness) -> None:
    """The reply is the report's content, and no cage call runs for it."""
    reply = harness.gateway.call(_bearer(harness.token), SELF_CHECK_TOOL, {}, BASE_URL)

    assert reply == CheckReport(scope="dev", checks=CHECKS).content()
    assert reply["ok"] is False
    assert harness.runner.calls == []


def test_the_self_check_runs_while_the_snapshot_is_in_use(harness: Harness) -> None:
    """The check runs on the snapshot in force, held in use, released afterwards."""
    harness.gateway.call(_bearer(harness.token), SELF_CHECK_TOOL, {}, BASE_URL)

    assert harness.self_check.runs == [(SNAPSHOT, "dev", 1)]
    assert harness.live._uses == {}


def test_the_self_check_sets_last_used_at(harness: Harness) -> None:
    """The self-check authenticates the token as any call does."""
    harness.clock.moment = LATER

    harness.gateway.call(_bearer(harness.token), SELF_CHECK_TOOL, {}, BASE_URL)

    assert _last_used(harness) == LATER


@pytest.mark.parametrize("make_authorization", BAD_AUTHORIZATIONS)
def test_the_self_check_refuses_a_token_that_does_not_authenticate(
    harness: Harness, make_authorization: MakeAuthorization
) -> None:
    """The self-check gets the one token refusal, and runs no check."""
    assert _self_check_refusal(harness, make_authorization(harness)) == TOKEN_REFUSAL
    assert harness.self_check.runs == []


def test_the_self_check_refuses_a_scope_the_config_does_not_define(
    harness: Harness,
) -> None:
    """The refusal names the scope, runs no check, and is audited."""
    token = harness.store.mint("ghost-bot", "ghost", None)

    refusal = _self_check_refusal(harness, _bearer(token))

    assert refusal == "scope 'ghost' is not defined in the config in force"
    assert harness.self_check.runs == []
    [line] = _audit_lines(harness)
    assert line["action"] == SELF_CHECK_TOOL
    assert line["token_name"] == "ghost-bot"
    assert line["refusal"] == refusal


def test_the_self_check_refuses_any_input(harness: Harness) -> None:
    """The refusal names the arguments sorted, runs no check, and is audited."""
    arguments: dict[str, object] = {"scope": "ops", "deep": True}

    refusal = _self_check_refusal(harness, _bearer(harness.token), arguments)

    assert refusal == (
        "tool 'agent-proxy_self_check' takes no input, got ['deep', 'scope']"
    )
    assert harness.self_check.runs == []
    [line] = _audit_lines(harness)
    assert line["arguments"] == arguments
    assert line["refusal"] == refusal


def test_the_self_checks_audit_line(harness: Harness) -> None:
    """One line holds the call's start, token, tool, and no cage's output."""
    harness.clock.moment = LATER

    harness.gateway.call(_bearer(harness.token), SELF_CHECK_TOOL, {}, BASE_URL)

    [line] = _audit_lines(harness)
    duration_ms = line.pop("duration_ms")
    call_id = line.pop("call_id")
    assert isinstance(duration_ms, int)
    assert duration_ms >= 0
    assert isinstance(call_id, str)
    assert re.fullmatch(CALL_ID_PATTERN, call_id)
    assert line == {
        "timestamp": LATER.isoformat(),
        "token_name": "ci-bot",
        "scope": "dev",
        "action": SELF_CHECK_TOOL,
        "arguments": {},
        "arguments_cut": None,
        "exit_code": None,
        "stdout_bytes": None,
        "stderr_bytes": None,
        "truncated": False,
        "refusal": None,
        "credential": None,
        "upload": None,
    }


def test_a_failed_audit_write_withholds_the_report(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A self-check whose line cannot be written is refused, its report withheld."""
    fail_next_write_after_half(monkeypatch)

    refusal = _self_check_refusal(harness, _bearer(harness.token))

    assert AUDIT_REFUSAL.fullmatch(refusal)
    assert len(harness.self_check.runs) == 1


def test_a_latched_writer_refuses_the_self_check_before_authenticating(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A latched writer refuses at once: no use recorded, no check, no line."""
    _latch(harness.audit, monkeypatch)

    assert AUDIT_REFUSAL.fullmatch(_self_check_refusal(harness, _bearer(harness.token)))
    assert _last_used(harness) is None
    assert harness.self_check.runs == []
    assert _audit_lines(harness) == []


def _check_scopes_refusal(harness: Harness, scope_name: str | None) -> str:
    with pytest.raises(CallRefusedError) as caught:
        harness.gateway.check_scopes(scope_name)
    return str(caught.value)


def test_check_scopes_reports_the_one_scope_named(harness: Harness) -> None:
    """A named scope gets one report, checked on the snapshot held in use."""
    reports = harness.gateway.check_scopes("ops")

    assert reports == [CheckReport(scope="ops", checks=CHECKS).content()]
    assert harness.self_check.runs == [(SNAPSHOT, "ops", 1)]
    assert harness.live._uses == {}


def test_check_scopes_reports_every_scope_by_name_under_one_use(
    harness: Harness,
) -> None:
    """With no scope named, every scope is checked in name order, in one use."""
    reports = harness.gateway.check_scopes(None)

    assert [report["scope"] for report in reports] == ["dev", "ops"]
    assert harness.self_check.runs == [(SNAPSHOT, "dev", 1), (SNAPSHOT, "ops", 1)]
    assert harness.live._uses == {}


def test_check_scopes_refuses_an_undefined_scope_with_no_audit_line(
    harness: Harness,
) -> None:
    """The refusal names the scope and the defined ones; nothing runs or is audited."""
    refusal = _check_scopes_refusal(harness, "ghost")

    assert refusal == (
        "scope 'ghost' is not defined in the config in force;"
        " defined scopes are ['dev', 'ops']"
    )
    assert harness.self_check.runs == []
    assert _audit_lines(harness) == []


def test_check_scopes_is_refused_while_the_audit_log_is_unavailable(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A latched writer refuses the check before it runs, with no line."""
    _latch(harness.audit, monkeypatch)

    refusal = _check_scopes_refusal(harness, None)

    assert refusal == "the audit log is unavailable, so the check is refused"
    assert harness.self_check.runs == []
    assert _audit_lines(harness) == []


def test_check_scopes_writes_one_audit_line_per_scope(harness: Harness) -> None:
    """Each scope's line has no token, no arguments, and no cage's output."""
    harness.clock.moment = LATER

    harness.gateway.check_scopes(None)

    lines = _audit_lines(harness)
    call_ids = [line.pop("call_id") for line in lines]
    durations = [line.pop("duration_ms") for line in lines]
    assert len(set(call_ids)) == len(call_ids) == 2
    assert all(
        isinstance(call_id, str) and re.fullmatch(CALL_ID_PATTERN, call_id)
        for call_id in call_ids
    )
    assert all(isinstance(ms, int) and ms >= 0 for ms in durations)
    assert lines == [
        {
            "timestamp": LATER.isoformat(),
            "token_name": None,
            "scope": scope,
            "action": SELF_CHECK_TOOL,
            "arguments": {},
            "arguments_cut": None,
            "exit_code": None,
            "stdout_bytes": None,
            "stderr_bytes": None,
            "truncated": False,
            "refusal": None,
            "credential": None,
            "upload": None,
        }
        for scope in ("dev", "ops")
    ]


def test_check_scopes_withholds_the_reports_when_a_line_cannot_be_written(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first scope's failed line refuses the request; no later scope runs."""
    fail_next_write_after_half(monkeypatch)

    refusal = _check_scopes_refusal(harness, None)

    assert AUDIT_REFUSAL.fullmatch(refusal)
    assert [scope for _, scope, _ in harness.self_check.runs] == ["dev"]
    assert harness.live._uses == {}


UPLOAD_CREATE_SPEC = ToolSpec(
    UPLOAD_CREATE_TOOL, UPLOAD_CREATE_INPUT_SCHEMA, UPLOAD_CREATE_DESCRIPTION
)
UPLOAD_DELETE_SPEC = ToolSpec(
    UPLOAD_DELETE_TOOL, UPLOAD_DELETE_INPUT_SCHEMA, UPLOAD_DELETE_DESCRIPTION
)


def _ops_token(harness: Harness) -> str:
    """Mint a token of ops, the scope whose grant takes an upload, as ops-bot."""
    return harness.store.mint("ops-bot", "ops", None)


def _upload(harness: Harness, owner: str = "ops-bot", scope: str = "ops") -> str:
    """Store a filled upload of the token named owner, and return its ID."""
    created = harness.uploads.create(owner, scope, MAX_LIVE_UPLOADS)
    writer = harness.uploads.open_fill(created.upload_id, created.secret, 64)
    writer.write(b"report")
    writer.commit()
    return created.upload_id


def _upload_count(harness: Harness) -> int:
    with closing(sqlite3.connect(harness.uploads_path)) as connection:
        (count,) = connection.execute("SELECT COUNT(*) FROM uploads").fetchone()
    return count


def _call_refusal(
    harness: Harness, token: str, tool: str, arguments: dict[str, object]
) -> str:
    with pytest.raises(CallRefusedError) as caught:
        harness.gateway.call(_bearer(token), tool, arguments, BASE_URL)
    return str(caught.value)


def _create(harness: Harness, token: str) -> Mapping[str, object]:
    return harness.gateway.call(_bearer(token), UPLOAD_CREATE_TOOL, {}, BASE_URL)


def _without_timing(line: dict[str, object]) -> dict[str, object]:
    """Return line without its call ID and duration, after checking their form."""
    call_id = line.pop("call_id")
    duration_ms = line.pop("duration_ms")
    assert isinstance(call_id, str)
    assert re.fullmatch(CALL_ID_PATTERN, call_id)
    assert isinstance(duration_ms, int)
    assert duration_ms >= 0
    return line


def test_both_upload_tools_list_when_uploads_are_open_for_the_scope(
    harness: Harness,
) -> None:
    """Uploads on and a grant whose action takes an upload list both tools."""
    listed = harness.gateway.list_tools(_bearer(_ops_token(harness)))

    assert listed == [
        SELF_CHECK_SPEC,
        UPLOAD_CREATE_SPEC,
        UPLOAD_DELETE_SPEC,
        ToolSpec("other_attach", TOOLS_MANIFEST.actions["attach"].input_schema),
        ToolSpec(
            "other_count_bytes", TOOLS_MANIFEST.actions["count_bytes"].input_schema
        ),
        ToolSpec("other_echo", TOOLS_MANIFEST.actions["echo"].input_schema),
    ]


def test_no_upload_tool_lists_when_uploads_are_off(harness: Harness) -> None:
    """With uploads off, a scope with an upload-taking grant lists neither tool."""
    harness.live.reload(lambda: UPLOADS_OFF)

    listed = harness.gateway.list_tools(_bearer(_ops_token(harness)))

    assert [spec.name for spec in listed] == [
        SELF_CHECK_TOOL,
        "other_attach",
        "other_count_bytes",
        "other_echo",
    ]


def test_no_upload_tool_lists_for_a_scope_with_no_upload_taking_grant(
    harness: Harness,
) -> None:
    """A scope whose script action names no upload input lists neither tool."""
    listed = harness.gateway.list_tools(_bearer(harness.token))

    assert [spec.name for spec in listed] == [
        SELF_CHECK_TOOL,
        "tools_count_bytes",
        "tools_echo",
    ]


def test_create_replies_with_the_upload_s_id_url_expiry_and_cap(
    harness: Harness,
) -> None:
    """The URL is the request's base URL, the upload's path, and a secret."""
    reply = _create(harness, _ops_token(harness))

    upload_id = reply["upload_id"]
    url = reply["url"]
    assert isinstance(upload_id, str)
    assert re.fullmatch(UPLOAD_ID_PATTERN, upload_id)
    assert isinstance(url, str)
    assert re.fullmatch(
        re.escape(f"{BASE_URL}uploads/{upload_id}/") + r"[A-Za-z0-9_-]{43}", url
    )
    assert reply == {
        "upload_id": upload_id,
        "url": url,
        "expires_at": (MINTED_AT + UPLOAD_LIFETIME).isoformat(),
        "max_bytes": 2 * 2**20,
    }


def test_create_s_url_carries_the_secret_that_fills_the_upload(
    harness: Harness,
) -> None:
    """The secret at the URL's end opens the upload for its one file."""
    reply = _create(harness, _ops_token(harness))
    upload_id = str(reply["upload_id"])
    secret = str(reply["url"]).rpartition("/")[2]

    writer = harness.uploads.open_fill(upload_id, secret, 64)
    writer.write(b"report")
    writer.commit()

    assert harness.uploads.resolve("ops-bot", upload_id).read_bytes() == b"report"


def test_create_s_upload_belongs_to_the_calling_token(harness: Harness) -> None:
    """The store records the token's name and scope as the upload's owner."""
    reply = _create(harness, _ops_token(harness))

    assert harness.uploads.owner(str(reply["upload_id"])) == ("ops-bot", "ops")


def test_create_s_audit_line_names_its_upload(harness: Harness) -> None:
    """One line holds the token, the tool, and the upload's ID."""
    harness.clock.moment = LATER

    reply = _create(harness, _ops_token(harness))

    [line] = _audit_lines(harness)
    assert _without_timing(line) == {
        "timestamp": LATER.isoformat(),
        "token_name": "ops-bot",
        "scope": "ops",
        "action": UPLOAD_CREATE_TOOL,
        "arguments": {},
        "arguments_cut": None,
        "exit_code": None,
        "stdout_bytes": None,
        "stderr_bytes": None,
        "truncated": False,
        "refusal": None,
        "credential": None,
        "upload": {"id": reply["upload_id"]},
    }


def test_create_releases_the_snapshot_it_held(harness: Harness) -> None:
    """The create holds the snapshot in force while it runs, and no longer."""
    _create(harness, _ops_token(harness))

    assert harness.live._uses == {}


def _uploads_off(harness: Harness) -> str:
    harness.live.reload(lambda: UPLOADS_OFF)
    return _ops_token(harness)


def _no_upload_grant(harness: Harness) -> str:
    return harness.token


def _undefined_scope(harness: Harness) -> str:
    return harness.store.mint("ghost-bot", "ghost", None)


@pytest.mark.parametrize(
    ("make_token", "refusal"),
    [
        pytest.param(
            _uploads_off, "uploads are off in the config in force", id="uploads-off"
        ),
        pytest.param(
            _no_upload_grant,
            "scope 'dev' has no grant of an action that takes an upload input",
            id="no-upload-grant",
        ),
        pytest.param(
            _undefined_scope,
            "scope 'ghost' is not defined in the config in force",
            id="undefined-scope",
        ),
    ],
)
def test_create_is_refused_and_audited_when_uploads_are_not_open(
    harness: Harness, make_token: Callable[[Harness], str], refusal: str
) -> None:
    """No upload is stored, and the one line holds the refusal."""
    token = make_token(harness)

    assert _call_refusal(harness, token, UPLOAD_CREATE_TOOL, {}) == refusal

    assert _upload_count(harness) == 0
    [line] = _audit_lines(harness)
    assert line["action"] == UPLOAD_CREATE_TOOL
    assert line["refusal"] == refusal
    assert line["upload"] is None


def test_create_refuses_any_input(harness: Harness) -> None:
    """The create's schema takes no property; the refusal names the violation."""
    refusal = _call_refusal(
        harness, _ops_token(harness), UPLOAD_CREATE_TOOL, {"size": 5}
    )

    assert refusal == "$: Additional properties are not allowed ('size' was unexpected)"
    assert _upload_count(harness) == 0


def test_create_past_the_live_upload_limit_is_refused_with_the_store_s_text(
    harness: Harness,
) -> None:
    """The config's limit reaches the store, and its refusal reaches the caller."""
    token = _ops_token(harness)
    for _ in range(MAX_LIVE_UPLOADS):
        _create(harness, token)

    refusal = _call_refusal(harness, token, UPLOAD_CREATE_TOOL, {})

    assert refusal == (
        f"token 'ops-bot' holds {MAX_LIVE_UPLOADS} live uploads, and the limit is"
        f" {MAX_LIVE_UPLOADS}; delete one or wait for one to expire"
    )
    assert _audit_lines(harness)[-1]["refusal"] == refusal


def test_create_refuses_a_token_that_does_not_authenticate(harness: Harness) -> None:
    """The create gets the one token refusal, and stores nothing."""
    refusal = _call_refusal(harness, UNKNOWN_TOKEN, UPLOAD_CREATE_TOOL, {})

    assert refusal == TOKEN_REFUSAL
    assert _upload_count(harness) == 0


def test_an_unreadable_upload_store_refuses_a_create(harness: Harness) -> None:
    """A store file that is not SQLite gives the fixed refusal, audited."""
    token = _ops_token(harness)
    harness.uploads_path.write_bytes(NOT_SQLITE)

    refusal = _call_refusal(harness, token, UPLOAD_CREATE_TOOL, {})

    assert refusal == UPLOAD_STORE_REFUSAL
    [line] = _audit_lines(harness)
    assert line["refusal"] == UPLOAD_STORE_REFUSAL


def test_delete_removes_the_token_s_upload_and_replies_deleted(
    harness: Harness,
) -> None:
    """The reply says the upload is deleted, and the store holds it no longer."""
    token = _ops_token(harness)
    upload_id = _upload(harness)

    reply = harness.gateway.call(
        _bearer(token), UPLOAD_DELETE_TOOL, {"upload_id": upload_id}, BASE_URL
    )

    assert reply == {"deleted": True}
    assert harness.uploads.owner(upload_id) is None


def test_delete_s_audit_line_names_its_upload(harness: Harness) -> None:
    """One line holds the token, the tool, the arguments, and the upload's ID."""
    token = _ops_token(harness)
    upload_id = _upload(harness)

    harness.gateway.call(
        _bearer(token), UPLOAD_DELETE_TOOL, {"upload_id": upload_id}, BASE_URL
    )

    [line] = _audit_lines(harness)
    assert _without_timing(line) == {
        "timestamp": MINTED_AT.isoformat(),
        "token_name": "ops-bot",
        "scope": "ops",
        "action": UPLOAD_DELETE_TOOL,
        "arguments": {"upload_id": upload_id},
        "arguments_cut": None,
        "exit_code": None,
        "stdout_bytes": None,
        "stderr_bytes": None,
        "truncated": False,
        "refusal": None,
        "credential": None,
        "upload": {"id": upload_id},
    }


def test_delete_runs_when_uploads_are_off(harness: Harness) -> None:
    """A reload that turns uploads off leaves each upload deletable."""
    token = _ops_token(harness)
    upload_id = _upload(harness)
    harness.live.reload(lambda: UPLOADS_OFF)

    reply = harness.gateway.call(
        _bearer(token), UPLOAD_DELETE_TOOL, {"upload_id": upload_id}, BASE_URL
    )

    assert reply == {"deleted": True}


def test_delete_runs_for_a_scope_with_no_upload_taking_grant(
    harness: Harness,
) -> None:
    """A token can free its own upload whatever its scope grants."""
    upload_id = _upload(harness, "ci-bot", "dev")

    reply = harness.gateway.call(
        _bearer(harness.token), UPLOAD_DELETE_TOOL, {"upload_id": upload_id}, BASE_URL
    )

    assert reply == {"deleted": True}


def test_delete_gives_one_refusal_for_another_token_s_upload_and_an_unknown_one(
    harness: Harness,
) -> None:
    """Another token's upload stays, and its refusal is the unknown one's."""
    ops = _ops_token(harness)
    upload_id = _upload(harness)
    arguments: dict[str, object] = {"upload_id": upload_id}

    foreign = _call_refusal(harness, harness.token, UPLOAD_DELETE_TOOL, arguments)
    assert harness.uploads.owner(upload_id) == ("ops-bot", "ops")
    harness.gateway.call(_bearer(ops), UPLOAD_DELETE_TOOL, arguments, BASE_URL)
    unknown = _call_refusal(harness, harness.token, UPLOAD_DELETE_TOOL, arguments)

    assert foreign == unknown
    assert [line["refusal"] for line in _audit_lines(harness)] == [
        foreign,
        None,
        unknown,
    ]


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        pytest.param({}, "$: 'upload_id' is a required property", id="missing"),
        pytest.param(
            {"upload_id": 5}, "$.upload_id: 5 is not of type 'string'", id="not-string"
        ),
        pytest.param(
            {"upload_id": UNKNOWN_UPLOAD, "force": True},
            "$: Additional properties are not allowed ('force' was unexpected)",
            id="extra",
        ),
    ],
)
def test_delete_refuses_input_its_schema_does_not_take(
    harness: Harness, arguments: dict[str, object], refusal: str
) -> None:
    """The refusal names the violation, and the line records it."""
    assert _call_refusal(harness, harness.token, UPLOAD_DELETE_TOOL, arguments) == (
        refusal
    )

    [line] = _audit_lines(harness)
    assert line["refusal"] == refusal
    assert line["upload"] is None


def test_an_unreadable_upload_store_refuses_a_delete(harness: Harness) -> None:
    """A store file that is not SQLite gives the fixed refusal."""
    harness.uploads_path.write_bytes(NOT_SQLITE)

    refusal = _call_refusal(
        harness, harness.token, UPLOAD_DELETE_TOOL, {"upload_id": UNKNOWN_UPLOAD}
    )

    assert refusal == UPLOAD_STORE_REFUSAL


def test_a_delete_whose_file_cannot_be_removed_still_deletes_the_upload(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """The record is gone, so the delete succeeds and is audited; a warning names it."""
    token = _ops_token(harness)
    upload_id = _upload(harness)
    uploads_dir = harness.uploads_path.parent / "uploads"
    uploads_dir.chmod(0o500)
    try:
        reply = harness.gateway.call(
            _bearer(token), UPLOAD_DELETE_TOOL, {"upload_id": upload_id}, BASE_URL
        )
    finally:
        uploads_dir.chmod(0o700)

    assert reply == {"deleted": True}
    assert harness.uploads.owner(upload_id) is None
    [line] = _audit_lines(harness)
    assert line["refusal"] is None
    assert line["upload"] == {"id": upload_id}
    assert any(upload_id in message for message in caplog.messages)


def test_an_action_call_uses_a_filled_upload_after_uploads_are_turned_off(
    harness: Harness,
) -> None:
    """A reload that turns uploads off leaves each filled upload usable."""
    token = _ops_token(harness)
    upload_id = _upload(harness)
    harness.live.reload(lambda: UPLOADS_OFF)

    harness.gateway.call(_bearer(token), "other_attach", {"file": upload_id}, BASE_URL)

    [call] = harness.runner.calls
    assert call.uploads == {"file": str(harness.uploads.resolve("ops-bot", upload_id))}


def test_an_action_call_gives_the_runner_each_upload_s_host_path(
    harness: Harness,
) -> None:
    """The cage call maps the upload input to the file; the arguments keep the ID."""
    token = _ops_token(harness)
    upload_id = _upload(harness)
    arguments: dict[str, object] = {"file": upload_id, "title": "Q3"}

    harness.gateway.call(_bearer(token), "other_attach", arguments, BASE_URL)

    [call] = harness.runner.calls
    host_path = harness.uploads.resolve("ops-bot", upload_id)
    assert call.uploads == {"file": str(host_path)}
    assert call.arguments == arguments


def test_an_action_call_s_audit_line_holds_the_upload_id_as_passed(
    harness: Harness,
) -> None:
    """The line records the ID the agent passed, never the file's path."""
    token = _ops_token(harness)
    upload_id = _upload(harness)

    harness.gateway.call(_bearer(token), "other_attach", {"file": upload_id}, BASE_URL)

    [line] = _audit_lines(harness)
    assert line["arguments"] == {"file": upload_id}
    assert line["upload"] is None


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"file": 5}, id="not-string"),
        pytest.param({"title": "Q3"}, id="absent"),
    ],
)
def test_an_upload_input_that_is_not_a_string_is_left_to_the_schema(
    harness: Harness, arguments: dict[str, object]
) -> None:
    """Only a string resolves; any other value reaches the runner's input check."""
    harness.gateway.call(
        _bearer(_ops_token(harness)), "other_attach", arguments, BASE_URL
    )

    [call] = harness.runner.calls
    assert call.uploads == {}


def _unknown_upload(harness: Harness) -> str:
    return UNKNOWN_UPLOAD


def _foreign_upload(harness: Harness) -> str:
    return _upload(harness, "ci-bot", "dev")


def _unfilled_upload(harness: Harness) -> str:
    return harness.uploads.create("ops-bot", "ops", MAX_LIVE_UPLOADS).upload_id


def _expired_upload(harness: Harness) -> str:
    upload_id = _upload(harness)
    harness.clock.moment = MINTED_AT + UPLOAD_LIFETIME
    return upload_id


def _deleted_upload(harness: Harness) -> str:
    upload_id = _upload(harness)
    harness.uploads.delete("ops-bot", upload_id)
    return upload_id


def _malformed_upload(harness: Harness) -> str:
    return "../../etc/passwd"


@pytest.mark.parametrize(
    "make_upload",
    [
        pytest.param(_unknown_upload, id="unknown"),
        pytest.param(_foreign_upload, id="another-token-s"),
        pytest.param(_unfilled_upload, id="no-file-yet"),
        pytest.param(_expired_upload, id="expired"),
        pytest.param(_deleted_upload, id="deleted"),
        pytest.param(_malformed_upload, id="malformed"),
    ],
)
def test_an_action_call_naming_an_upload_it_cannot_use_is_refused_before_its_cage(
    harness: Harness, make_upload: Callable[[Harness], str]
) -> None:
    """The store's refusal reaches the caller and the line; nothing else runs."""
    token = _ops_token(harness)
    upload_id = make_upload(harness)

    refusal = _call_refusal(harness, token, "other_attach", {"file": upload_id})

    assert repr(upload_id) in refusal
    assert harness.runner.calls == []
    assert harness.provided.resolves == []
    [line] = _audit_lines(harness)
    assert line["refusal"] == refusal
    assert line["arguments"] == {"file": upload_id}


def test_an_action_call_gives_one_refusal_for_another_token_s_upload_and_an_unknown_one(
    harness: Harness,
) -> None:
    """The caller cannot tell another token's upload from one that never existed."""
    token = _ops_token(harness)
    upload_id = _upload(harness, "ci-bot", "dev")

    foreign = _call_refusal(harness, token, "other_attach", {"file": upload_id})
    harness.uploads.delete("ci-bot", upload_id)
    unknown = _call_refusal(harness, token, "other_attach", {"file": upload_id})

    assert foreign == unknown


def test_an_unreadable_upload_store_refuses_an_action_call(harness: Harness) -> None:
    """A store file that is not SQLite gives the fixed refusal before any cage."""
    token = _ops_token(harness)
    harness.uploads_path.write_bytes(NOT_SQLITE)

    refusal = _call_refusal(harness, token, "other_attach", {"file": UNKNOWN_UPLOAD})

    assert refusal == UPLOAD_STORE_REFUSAL
    assert harness.runner.calls == []

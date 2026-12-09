"""The MCP surface: the call path, its FastMCP glue, and the serving instance."""

import contextlib
import json
import logging
import re
import signal
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple, NoReturn, Protocol, Self, cast

import uvicorn
from anyio import to_thread
from docker import DockerClient
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.http import StarletteWithLifespan
from fastmcp.server.providers import Provider
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.versions import VersionSpec
from pydantic import PrivateAttr
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from agent_proxy import plugins
from agent_proxy.audit import AuditError, AuditRecord, AuditWriter, audit_refusal
from agent_proxy.auth import TokenRecord, TokenStore, TokenStoreError
from agent_proxy.config import InstanceConfig
from agent_proxy.credentials import CredentialStore
from agent_proxy.egress import Allowlist, EgressProxies, cage_network
from agent_proxy.errors import ProxyError
from agent_proxy.plugins import CommandAction, ScriptAction, schema_violations
from agent_proxy.providers import ProvidedCredentials
from agent_proxy.reload import (
    CONTROL_SOCKET_NAME,
    ControlServer,
    LiveConfig,
    Snapshot,
    build_snapshot,
)
from agent_proxy.results import OverflowSweeper, OverflowWriteError, new_call_id
from agent_proxy.runner import (
    CageCall,
    CageFailedError,
    CageLimiter,
    CageRunner,
    CageTimeoutError,
    Outcome,
    ensure_verifier,
    limit_warnings,
    remove_left_cages,
)
from agent_proxy.selfcheck import (
    SELF_CHECK_INPUT_SCHEMA,
    SELF_CHECK_TOOL,
    CheckReport,
    SelfCheck,
)
from agent_proxy.uploads import (
    CreatedUpload,
    UploadFilledError,
    UploadNotFoundError,
    UploadStore,
    UploadSweeper,
    UploadTooLargeError,
    UploadWriter,
)

REFUSAL_PREFIX = "agent-proxy refused: "
TOKENLESS_LINE_INTERVAL = timedelta(seconds=60)
UPLOAD_CREATE_TOOL = "agent-proxy_upload_create"
UPLOAD_DELETE_TOOL = "agent-proxy_upload_delete"
UPLOAD_CREATE_INPUT_SCHEMA: Mapping[str, object] = MappingProxyType(
    {"type": "object", "properties": {}, "additionalProperties": False}
)
UPLOAD_CREATE_DESCRIPTION = (
    "Create an upload, to pass a file to an action input that takes one."
    " Send the file's bytes with curl --upload-file <path> '<url>', using the"
    " url this tool returns; the URL takes one file of at most max_bytes."
    " Then pass upload_id as the action's upload input. The upload expires at"
    " expires_at, one hour after its creation; delete it with"
    f" {UPLOAD_DELETE_TOOL} when you are done with it."
)
UPLOAD_DELETE_INPUT_SCHEMA: Mapping[str, object] = MappingProxyType(
    {
        "type": "object",
        "properties": {"upload_id": {"type": "string"}},
        "required": ["upload_id"],
        "additionalProperties": False,
    }
)
UPLOAD_DELETE_DESCRIPTION = (
    "Delete an upload of this token and its file. This frees the upload's slot"
    " under the limit of live uploads a token holds at once."
)
UPLOAD_PUT_ACTION = "agent-proxy_upload_put"
_BEARER_SCHEME = "bearer"
_UNAUTHENTICATED_REFUSAL = "the bearer token is missing, unknown, revoked, or expired"
_STORE_UNREADABLE_REFUSAL = "the token store could not be read"
_UPLOAD_STORE_REFUSAL = "the upload store could not be read or written"
_UPLOADS_OFF_REFUSAL = "uploads are off in the config in force"
_PUT_NOT_FOUND_REFUSAL = "no live upload takes this URL"
_PUT_CUT_OFF_REFUSAL = "the request ended before its body did"
_UPLOAD_PATH = "uploads/{upload_id}/{secret}"
_CONTENT_LENGTH_HEADER = "content-length"
_SERVER_NAME = "agent-proxy"
_MCP_PATH = "/mcp"
_AUTHORIZATION_HEADER = "authorization"
_HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_AFTER_START_ERRORS = (CageTimeoutError, CageFailedError, OverflowWriteError)

_logger = logging.getLogger(__name__)


class CallRefusedError(ProxyError):
    """The proxy refuses a call; str() is the refusal without REFUSAL_PREFIX."""


class PutRefusedError(ProxyError):
    """The proxy refuses a PUT to an upload URL with an HTTP status.

    str() is the refusal without REFUSAL_PREFIX.
    """

    def __init__(self, status: HTTPStatus, refusal: str) -> None:
        """Hold the status the PUT is answered with, and the refusal."""
        super().__init__(refusal)
        self.status = status


class _Holder(Protocol):
    """Whom an audit line names: a verified token, or an upload's owner."""

    @property
    def name(self) -> str: ...

    @property
    def scope(self) -> str: ...


class _Owner(NamedTuple):
    """The token name and scope an upload was created under."""

    name: str
    scope: str


@dataclass(frozen=True)
class ToolSpec:
    """One listed tool: its name, its input schema, and its MCP description."""

    name: str
    input_schema: Mapping[str, object]
    description: str | None = None


_UPLOAD_SPECS = (
    ToolSpec(UPLOAD_CREATE_TOOL, UPLOAD_CREATE_INPUT_SCHEMA, UPLOAD_CREATE_DESCRIPTION),
    ToolSpec(UPLOAD_DELETE_TOOL, UPLOAD_DELETE_INPUT_SCHEMA, UPLOAD_DELETE_DESCRIPTION),
)


@dataclass(frozen=True)
class _Call:
    """One tools/call as received, with its ID and its start."""

    call_id: str
    tool: str
    arguments: Mapping[str, object]
    started_at: datetime
    started: float

    def outcome_line(self, token: TokenRecord, outcome: Outcome) -> AuditRecord:
        """Return the audit record of a call whose cage ran."""
        return AuditRecord(
            timestamp=self.started_at,
            call_id=self.call_id,
            token_name=token.name,
            scope=token.scope,
            action=self.tool,
            arguments=self.arguments,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            stdout_bytes=outcome.stdout_bytes,
            stderr_bytes=outcome.stderr_bytes,
            truncated=outcome.truncated,
            refusal=None,
        )

    def check_line(self, token_name: str | None, scope: str) -> AuditRecord:
        """Return the audit record of a self-check of scope that ran.

        token_name is None when the operator's command asked for the check. No
        single cage's output is the result, so the output fields are None.
        """
        return AuditRecord(
            timestamp=self.started_at,
            call_id=self.call_id,
            token_name=token_name,
            scope=scope,
            action=self.tool,
            arguments=self.arguments,
            exit_code=None,
            duration_ms=self._elapsed_ms(),
            stdout_bytes=None,
            stderr_bytes=None,
            truncated=False,
            refusal=None,
        )

    def upload_line(self, token: _Holder, upload: Mapping[str, object]) -> AuditRecord:
        """Return the audit record of an upload call that ran, with its upload field.

        upload holds the upload's ID, and for a stored file its size and
        SHA-256.
        """
        return AuditRecord(
            timestamp=self.started_at,
            call_id=self.call_id,
            token_name=token.name,
            scope=token.scope,
            action=self.tool,
            arguments=self.arguments,
            exit_code=None,
            duration_ms=self._elapsed_ms(),
            stdout_bytes=None,
            stderr_bytes=None,
            truncated=False,
            refusal=None,
            upload=upload,
        )

    def refusal_line(self, token: _Holder | None, refusal: str) -> AuditRecord:
        """Return the audit record of a call refused now with refusal.

        token is None when no token verified, nor any upload URL's secret.
        Anyone who reaches the port can make such a call, so its line holds
        none of the call's arguments.
        """
        return AuditRecord(
            timestamp=self.started_at,
            call_id=self.call_id,
            token_name=None if token is None else token.name,
            scope=None if token is None else token.scope,
            action=self.tool,
            arguments=None if token is None else self.arguments,
            exit_code=None,
            duration_ms=self._elapsed_ms(),
            stdout_bytes=None,
            stderr_bytes=None,
            truncated=False,
            refusal=refusal,
        )

    def _elapsed_ms(self) -> int:
        return round((time.monotonic() - self.started) * 1000)


class CallGateway:
    """Lists the tools a bearer token's scope grants, and runs each call of one.

    Every call is refused or run, then audited in one line, except a call
    with no verified token: such calls write at most one line each
    TOKENLESS_LINE_INTERVAL, and that line counts the ones that wrote none. A
    call whose line cannot be written is refused, and its result is withheld.
    """

    def __init__(
        self,
        tokens: TokenStore,
        live: LiveConfig,
        runner: CageRunner,
        provided: ProvidedCredentials,
        self_check: SelfCheck,
        audit: AuditWriter,
        uploads: UploadStore,
        now: Callable[[], datetime],
    ) -> None:
        """Hold the stores and collaborators; now returns the current time in UTC."""
        self._tokens = tokens
        self._live = live
        self._runner = runner
        self._provided = provided
        self._self_check = self_check
        self._audit = audit
        self._uploads = uploads
        self._now = now
        self._tokenless_lock = threading.Lock()
        self._tokenless_line_at: datetime | None = None
        self._tokenless_unwritten = 0
        self._puts_lock = threading.Lock()
        self._puts_in_flight: set[str] = set()

    def list_tools(self, authorization: str | None) -> list[ToolSpec]:
        """Return the self-check and one spec per grant of the token's scope, by name.

        Both upload tools are listed too when uploads are open for the scope.
        The token is verified and its use is not recorded. The list is empty
        when the token does not verify or when the token store cannot be read.
        A token whose scope the config in force does not define lists the
        self-check alone.
        """
        token = _bearer_token(authorization)
        if token is None:
            return []
        try:
            record = self._tokens.verify(token)
        except TokenStoreError:
            return []
        if record is None:
            return []
        snapshot = self._live.current
        specs = [ToolSpec(SELF_CHECK_TOOL, SELF_CHECK_INPUT_SCHEMA)]
        scope = snapshot.config.scopes.get(record.scope)
        if scope is not None:
            for key in scope.grants:
                plugin, action = key.split(".", 1)
                schema = snapshot.manifests[plugin].tools[action].input_schema
                specs.append(ToolSpec(f"{plugin}_{action}", schema))
        if _uploads_refusal(snapshot, record.scope) is None:
            specs.extend(_UPLOAD_SPECS)
        return sorted(specs, key=lambda spec: spec.name)

    def call(
        self,
        authorization: str | None,
        tool: str,
        arguments: Mapping[str, object],
        base_url: str,
    ) -> Mapping[str, object]:
        """Run one call of tool with arguments, audit it, and return its content.

        The self-check tool returns its report, and each upload tool its reply;
        every other tool runs a cage. base_url is the URL the request reached
        the proxy at, ending in "/"; an upload's URL starts with it unless the
        config in force sets upload_base_url.

        Raises:
            CallRefusedError: the call is refused, or its audit line cannot be
                written; its message is the refusal without REFUSAL_PREFIX.
        """
        call = self._start(tool, arguments)
        if not self._audit.available:
            raise CallRefusedError(audit_refusal(call.call_id))
        try:
            token = self._authenticate(authorization)
        except CallRefusedError as error:
            self._refuse_tokenless(call, error)
        if tool == SELF_CHECK_TOOL:
            return self._self_check_call(call, token)
        if tool == UPLOAD_CREATE_TOOL:
            return self._upload_create_call(call, token, base_url)
        if tool == UPLOAD_DELETE_TOOL:
            return self._upload_delete_call(call, token)
        return self._cage_call(call, token)

    def _start(self, tool: str, arguments: Mapping[str, object]) -> _Call:
        """Return a call of tool with arguments, with a fresh ID, starting now."""
        return _Call(
            call_id=new_call_id(),
            tool=tool,
            arguments=arguments,
            started_at=self._now(),
            started=time.monotonic(),
        )

    def _cage_call(self, call: _Call, token: TokenRecord) -> Mapping[str, object]:
        """Run call in a cage, audit it, and return the outcome's content.

        Raises:
            CallRefusedError: the call is refused, or its audit line cannot be
                written; once the cage has started, that refusal says the
                action ran.
        """
        try:
            outcome = self._run(call, token)
        except _AFTER_START_ERRORS as error:
            refusal = str(error)
            self._write_ran(call.refusal_line(token, refusal))
            raise CallRefusedError(refusal) from error
        except ProxyError as error:
            self._refuse(call, token, error)
        self._write_ran(call.outcome_line(token, outcome))
        return outcome.content

    def _self_check_call(self, call: _Call, token: TokenRecord) -> Mapping[str, object]:
        """Check the token's scope, audit the call, and return the report's content.

        Raises:
            CallRefusedError: the call is refused, or its audit line cannot be
                written.
        """
        try:
            report = self._check(call, token.scope)
        except ProxyError as error:
            self._refuse(call, token, error)
        self._write(call.check_line(token.name, token.scope))
        return report.content()

    def _upload_create_call(
        self, call: _Call, token: TokenRecord, base_url: str
    ) -> Mapping[str, object]:
        """Create an upload of the token, audit the call, and return the reply.

        Raises:
            CallRefusedError: the call is refused, or its audit line cannot be
                written.
        """
        try:
            created, config = self._create_upload(call, token)
        except ProxyError as error:
            self._refuse(call, token, error)
        self._write(call.upload_line(token, {"id": created.upload_id}))
        path = _UPLOAD_PATH.format(upload_id=created.upload_id, secret=created.secret)
        return {
            "upload_id": created.upload_id,
            "url": f"{config.upload_base_url or base_url}{path}",
            "expires_at": created.expires_at.isoformat(),
            "max_bytes": config.max_upload_size,
        }

    def _create_upload(
        self, call: _Call, token: TokenRecord
    ) -> tuple[CreatedUpload, InstanceConfig]:
        """Create an upload of the token, holding the snapshot in force in use.

        Returns the upload and the config in force at its creation.

        Raises:
            CallRefusedError: uploads are not open for the token's scope, the
                call carries arguments, or the upload store cannot be read or
                written.
            UploadError: the token holds as many live uploads as the config
                allows.
        """
        with self._live.use() as snapshot:
            refusal = _uploads_refusal(snapshot, token.scope)
            if refusal is not None:
                raise CallRefusedError(refusal)
            _check_arguments(UPLOAD_CREATE_INPUT_SCHEMA, call.arguments)
            config = snapshot.config
            with _upload_store():
                created = self._uploads.create(
                    token.name, token.scope, config.max_live_uploads
                )
            return created, config

    def _upload_delete_call(
        self, call: _Call, token: TokenRecord
    ) -> Mapping[str, object]:
        """Delete an upload of the token, audit the call, and return the reply.

        No snapshot is checked, so a token can always free its own uploads.

        Raises:
            CallRefusedError: the call is refused, or its audit line cannot be
                written.
        """
        try:
            upload_id = self._delete_upload(call, token)
        except ProxyError as error:
            self._refuse(call, token, error)
        self._write(call.upload_line(token, {"id": upload_id}))
        return {"deleted": True}

    def _delete_upload(self, call: _Call, token: TokenRecord) -> str:
        """Delete the upload the call names, and return its ID.

        A file that cannot be removed once its record is gone is logged and
        left to the sweep, which removes every file with no live upload.

        Raises:
            CallRefusedError: the arguments break the delete's schema, or the
                upload store cannot be read or written.
            UploadNotFoundError: no live upload of the token has the ID.
        """
        _check_arguments(UPLOAD_DELETE_INPUT_SCHEMA, call.arguments)
        upload_id = cast("str", call.arguments["upload_id"])
        with _upload_store():
            try:
                self._uploads.delete(token.name, upload_id)
            except OSError as error:
                _logger.warning(
                    "upload %s is deleted, but its file stays until the next sweep: %s",
                    upload_id,
                    error,
                )
        return upload_id

    def open_put(
        self, upload_id: str, secret: str, declared_bytes: int | None
    ) -> "UploadPut":
        """Check a PUT to an upload's URL, and return the put that takes its body.

        declared_bytes is the request's Content-Length, or None when it
        declares none. A PUT refused before its secret verifies is audited
        under the tokenless interval, since anyone who reaches the port can
        send one; a PUT whose secret verifies is audited under the token name
        and scope its upload was created with. One PUT per upload is in
        flight at a time.

        Raises:
            PutRefusedError: the PUT is refused, and audited when its line is
                due.
        """
        call = self._start(UPLOAD_PUT_ACTION, {"upload_id": upload_id})
        if not self._audit.available:
            raise PutRefusedError(
                HTTPStatus.SERVICE_UNAVAILABLE, audit_refusal(call.call_id)
            )
        try:
            writer = self._open_writer(upload_id, secret, declared_bytes)
        except PutRefusedError as error:
            self._refuse_put_tokenless(call, error)
        except UploadFilledError as error:
            owner = self._put_owner(call, upload_id)
            self._refuse_put(
                call, owner, PutRefusedError(HTTPStatus.CONFLICT, str(error))
            )
        try:
            owner = self._put_owner(call, upload_id)
            if not self._claim_put(upload_id):
                self._refuse_put(
                    call,
                    owner,
                    PutRefusedError(HTTPStatus.CONFLICT, _in_flight_refusal(upload_id)),
                )
        except PutRefusedError:
            writer.abort()
            raise
        return UploadPut(
            call,
            owner,
            writer,
            self._write_put,
            lambda: self._release_put(upload_id),
        )

    def _open_writer(
        self, upload_id: str, secret: str, declared_bytes: int | None
    ) -> UploadWriter:
        """Return the store's writer for the upload, under the config in force.

        Raises:
            PutRefusedError: uploads are off, the declared length passes the
                largest file an upload takes, no live upload takes the URL, or
                the upload store cannot be read; no secret has verified.
            UploadFilledError: the secret verifies, and the upload holds a
                file already.
        """
        config = self._live.current.config
        if not config.uploads_enabled:
            raise PutRefusedError(HTTPStatus.SERVICE_UNAVAILABLE, _UPLOADS_OFF_REFUSAL)
        max_bytes = config.max_upload_size
        if declared_bytes is not None and declared_bytes > max_bytes:
            raise PutRefusedError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"the upload body of {declared_bytes} bytes passes the limit of"
                f" {max_bytes} bytes",
            )
        with _put_store():
            try:
                return self._uploads.open_fill(upload_id, secret, max_bytes)
            except UploadNotFoundError as error:
                raise _put_not_found() from error

    def _put_owner(self, call: _Call, upload_id: str) -> _Owner:
        """Return the owner of an upload whose URL's secret verified.

        Raises:
            PutRefusedError: the upload expired or went since its secret
                verified, or the upload store cannot be read; the PUT is
                refused as one with no verified secret.
        """
        try:
            with _put_store():
                owner = self._uploads.owner(upload_id)
            if owner is None:
                raise _put_not_found()
        except PutRefusedError as error:
            self._refuse_put_tokenless(call, error)
        return _Owner(*owner)

    def _claim_put(self, upload_id: str) -> bool:
        """Mark a PUT to upload_id in flight; False when one is already."""
        with self._puts_lock:
            if upload_id in self._puts_in_flight:
                return False
            self._puts_in_flight.add(upload_id)
            return True

    def _release_put(self, upload_id: str) -> None:
        with self._puts_lock:
            self._puts_in_flight.discard(upload_id)

    def _refuse_put(
        self, call: _Call, owner: _Owner, error: PutRefusedError
    ) -> NoReturn:
        """Audit a PUT whose secret verified as refused with error, then raise it.

        Raises:
            PutRefusedError: always; the audit refusal when the line cannot be
                written.
        """
        self._write_put(call.refusal_line(owner, str(error)))
        raise error

    def _refuse_put_tokenless(self, call: _Call, error: PutRefusedError) -> NoReturn:
        """Refuse a PUT with no verified secret, auditing it when a line is due.

        Raises:
            PutRefusedError: always; the audit refusal when a due line cannot
                be written.
        """
        try:
            self._audit_tokenless(call, str(error))
        except CallRefusedError as refused:
            raise PutRefusedError(
                HTTPStatus.SERVICE_UNAVAILABLE, str(refused)
            ) from error
        raise error

    def _write_put(self, line: AuditRecord) -> None:
        """Write a PUT's line to the audit log.

        Raises:
            PutRefusedError: the log cannot record the line.
        """
        try:
            self._write(line)
        except CallRefusedError as error:
            raise PutRefusedError(HTTPStatus.SERVICE_UNAVAILABLE, str(error)) from error

    def check_scopes(self, scope_name: str | None) -> list[dict[str, object]]:
        """Check scope_name, or every scope by name when None, and audit each.

        The snapshot in force is held in use for the whole request. Each
        scope's check writes one line with no token name; a refused request
        writes none.

        Raises:
            CallRefusedError: the audit log is unavailable, the scope is not
                defined in the config in force, or a scope's line cannot be
                written, which withholds every report.
        """
        if not self._audit.available:
            raise CallRefusedError(
                "the audit log is unavailable, so the check is refused"
            )
        with self._live.use() as snapshot:
            defined = sorted(snapshot.config.scopes)
            if scope_name is not None and scope_name not in defined:
                raise CallRefusedError(
                    f"{_undefined_scope_refusal(scope_name)};"
                    f" defined scopes are {defined!r}"
                )
            names = defined if scope_name is None else [scope_name]
            return [self._check_scope(snapshot, name) for name in names]

    def _check_scope(self, snapshot: Snapshot, scope_name: str) -> dict[str, object]:
        """Check scope_name on snapshot, audit it, and return the report's content.

        Raises:
            CallRefusedError: the audit line cannot be written.
        """
        call = self._start(SELF_CHECK_TOOL, {})
        report = self._self_check.run(snapshot, scope_name)
        self._write(call.check_line(None, scope_name))
        return report.content()

    def _check(self, call: _Call, scope_name: str) -> CheckReport:
        """Check scope_name, holding the snapshot in force in use throughout.

        Raises:
            CallRefusedError: the scope is not defined in the config in force,
                or the call carries arguments.
        """
        with self._live.use() as snapshot:
            if scope_name not in snapshot.config.scopes:
                raise CallRefusedError(_undefined_scope_refusal(scope_name))
            if call.arguments:
                raise CallRefusedError(
                    f"tool {SELF_CHECK_TOOL!r} takes no input, "
                    f"got {sorted(call.arguments)!r}"
                )
            return self._self_check.run(snapshot, scope_name)

    def _authenticate(self, authorization: str | None) -> TokenRecord:
        """Return the record of the call's token, recording its use.

        Raises:
            CallRefusedError: the token does not authenticate, or the token
                store cannot be read.
        """
        token = _bearer_token(authorization)
        try:
            record = None if token is None else self._tokens.authenticate(token)
        except TokenStoreError as error:
            raise CallRefusedError(_STORE_UNREADABLE_REFUSAL) from error
        if record is None:
            raise CallRefusedError(_UNAUTHENTICATED_REFUSAL)
        return record

    def _run(self, call: _Call, token: TokenRecord) -> Outcome:
        """Run call in a cage, holding the snapshot in force in use throughout.

        Each upload the call names resolves to its file, then the grant's
        provided credentials resolve, all before the cage takes its slot; the
        file paths and the values go to the runner with the call.

        Raises:
            CallRefusedError: the scope is not defined in the config in force,
                or the tool names no grant of it, or the upload store cannot
                be read.
            UploadNotFoundError: an upload the call names is not a filled,
                live upload of the token.
            ProvisionError: a provided credential the grant names has no value
                the call can use; no cage of the call has started.
            ProxyError: the runner refuses or fails the call.
        """
        with self._live.use() as snapshot:
            scope = snapshot.config.scopes.get(token.scope)
            if scope is None:
                raise CallRefusedError(_undefined_scope_refusal(token.scope))
            plugin, _, action_name = call.tool.partition("_")
            grant = scope.grants.get(f"{plugin}.{action_name}")
            if grant is None:
                raise CallRefusedError(
                    f"tool {call.tool!r} is not granted to scope {token.scope!r}"
                )
            action = snapshot.manifests[plugin].tools[action_name]
            uploads = self._resolve_uploads(token.name, action, call.arguments)
            provided = self._provided.resolve(snapshot, grant)
            return self._runner.run(
                CageCall(
                    call_id=call.call_id,
                    image=snapshot.config.plugins[plugin],
                    action=action,
                    grant=grant,
                    arguments=call.arguments,
                    network=cage_network(Allowlist.of(grant.domains, grant.cidrs)),
                    overflow_dir=snapshot.config.overflow_dir,
                    max_cages=snapshot.config.max_cages,
                    provided=provided,
                    uploads=uploads,
                )
            )

    def _resolve_uploads(
        self,
        token_name: str,
        action: CommandAction | ScriptAction,
        arguments: Mapping[str, object],
    ) -> dict[str, str]:
        """Return the host path of each upload a script action's input names.

        Only a string value resolves; any other is left to the input check,
        which refuses it, since an upload input is a string property.

        Raises:
            CallRefusedError: the upload store cannot be read.
            UploadNotFoundError: an upload is not a filled, live upload of the
                token.
        """
        if not isinstance(action, ScriptAction):
            return {}
        paths: dict[str, str] = {}
        with _upload_store():
            for name in action.upload_inputs:
                upload_id = arguments.get(name)
                if isinstance(upload_id, str):
                    paths[name] = str(self._uploads.resolve(token_name, upload_id))
        return paths

    def _refuse(self, call: _Call, token: TokenRecord, error: ProxyError) -> NoReturn:
        """Audit call as refused with error's text, then raise that refusal.

        Raises:
            CallRefusedError: always; the audit refusal when the line cannot be
                written.
        """
        refusal = str(error)
        self._write(call.refusal_line(token, refusal))
        raise CallRefusedError(refusal) from error

    def _refuse_tokenless(self, call: _Call, error: CallRefusedError) -> NoReturn:
        """Refuse call, which has no verified token, auditing it when a line is due.

        Raises:
            CallRefusedError: always; the audit refusal when a due line cannot
                be written.
        """
        refusal = str(error)
        self._audit_tokenless(call, refusal)
        raise CallRefusedError(refusal) from error

    def _audit_tokenless(self, call: _Call, refusal: str) -> None:
        """Audit call, refused with no verified token, when a line is due.

        A line is due when none was written yet or TOKENLESS_LINE_INTERVAL
        has passed since the last one. A call that writes no line, a failed
        write included, is counted in the next line's refusal.

        Raises:
            CallRefusedError: a due line cannot be written.
        """
        with self._tokenless_lock:
            now = self._now()
            last = self._tokenless_line_at
            if last is not None and now - last < TOKENLESS_LINE_INTERVAL:
                self._tokenless_unwritten += 1
                return
            line = call.refusal_line(
                None, _with_unwritten(refusal, self._tokenless_unwritten)
            )
            try:
                self._write(line)
            except CallRefusedError:
                self._tokenless_unwritten += 1
                raise
            self._tokenless_line_at = now
            self._tokenless_unwritten = 0

    def _write(self, line: AuditRecord) -> None:
        """Write line to the audit log.

        Raises:
            CallRefusedError: the log cannot record the line.
        """
        try:
            self._audit.write(line)
        except AuditError as error:
            raise CallRefusedError(audit_refusal(line.call_id)) from error

    def _write_ran(self, line: AuditRecord) -> None:
        """Write the line of a call whose cage ran to the audit log.

        Raises:
            CallRefusedError: the log cannot record the line; the refusal says
                the action ran and may have taken effect.
        """
        try:
            self._audit.write(line)
        except AuditError as error:
            raise CallRefusedError(_ran_audit_refusal(line.call_id)) from error


def _bearer_token(authorization: str | None) -> str | None:
    """Return the token of a "Bearer <token>" header, or None for any other form."""
    if authorization is None:
        return None
    scheme, space, token = authorization.partition(" ")
    if not space or scheme.lower() != _BEARER_SCHEME:
        return None
    return token


def _ran_audit_refusal(call_id: str) -> str:
    return (
        "the action ran and may have taken effect, but the audit log could not"
        f" record call {call_id}, so its result is withheld; check what it changed"
        " before a retry"
    )


def _with_unwritten(refusal: str, unwritten: int) -> str:
    """Return refusal, naming the unwritten calls with no verified token, if any."""
    if unwritten == 0:
        return refusal
    return (
        f"{refusal}; {unwritten} more calls with no verified token were refused"
        " since the last such line"
    )


def _undefined_scope_refusal(scope_name: str) -> str:
    return f"scope {scope_name!r} is not defined in the config in force"


def _uploads_refusal(snapshot: Snapshot, scope_name: str) -> str | None:
    """Return why uploads are not open for scope_name, or None when they are.

    Uploads are open when the config has them on and the scope grants a
    script action that names an upload input.
    """
    config = snapshot.config
    if not config.uploads_enabled:
        return _UPLOADS_OFF_REFUSAL
    scope = config.scopes.get(scope_name)
    if scope is None:
        return _undefined_scope_refusal(scope_name)
    for key in scope.grants:
        plugin, action_name = key.split(".", 1)
        action = snapshot.manifests[plugin].tools[action_name]
        if isinstance(action, ScriptAction) and action.upload_inputs:
            return None
    return f"scope {scope_name!r} has no grant of an action that takes an upload input"


def _check_arguments(
    schema: Mapping[str, object], arguments: Mapping[str, object]
) -> None:
    """Check arguments against a core tool's input schema.

    Raises:
        CallRefusedError: arguments break the schema; one line per violation.
    """
    violations = schema_violations(schema, arguments)
    if violations:
        raise CallRefusedError("\n".join(violations))


@contextlib.contextmanager
def _upload_store() -> Iterator[None]:
    """Turn the upload store's sqlite3.Error or OSError into its fixed refusal."""
    try:
        yield
    except (sqlite3.Error, OSError) as error:
        raise CallRefusedError(_UPLOAD_STORE_REFUSAL) from error


@contextlib.contextmanager
def _put_store() -> Iterator[None]:
    """Turn the upload store's sqlite3.Error or OSError into a PUT's 500."""
    try:
        yield
    except (sqlite3.Error, OSError) as error:
        raise _put_store_failed() from error


def _put_store_failed() -> PutRefusedError:
    return PutRefusedError(HTTPStatus.INTERNAL_SERVER_ERROR, _UPLOAD_STORE_REFUSAL)


def _put_not_found() -> PutRefusedError:
    return PutRefusedError(HTTPStatus.NOT_FOUND, _PUT_NOT_FOUND_REFUSAL)


def _in_flight_refusal(upload_id: str) -> str:
    return f"upload {upload_id!r} is taking a file from another PUT"


class UploadPut:
    """One PUT whose secret verified, its body on the way into its upload's file.

    Each method is synchronous, so the route runs each on a worker thread.
    The put ends at its commit, at its abort, at a write that fails, or at
    its close. At its end it frees its upload for the next PUT, once, and
    every end but a close writes its one audit line.
    """

    def __init__(
        self,
        call: _Call,
        owner: _Owner,
        writer: UploadWriter,
        write_line: Callable[[AuditRecord], None],
        release: Callable[[], None],
    ) -> None:
        """Hold the call, the upload's owner, its writer, and the line and slot.

        write_line raises PutRefusedError when the log cannot take a line.
        """
        self._call = call
        self._owner = owner
        self._writer = writer
        self._write_line = write_line
        self._release = release
        self._ended = False

    def write(self, chunk: bytes) -> None:
        """Write chunk to the upload's temporary file.

        Raises:
            PutRefusedError: the body passes the largest file the upload
                takes, or the chunk cannot be written; the put has ended.
        """
        try:
            self._writer.write(chunk)
        except UploadTooLargeError as error:
            self._refuse(
                PutRefusedError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(error)), error
            )
        except OSError as error:
            self._discard()
            self._refuse(_put_store_failed(), error)

    def commit(self) -> dict[str, object]:
        """Store the body as the upload's file, and return the 201 answer's body.

        Raises:
            PutRefusedError: the upload holds a file already, or expired or
                went during the body, or the store cannot record the file, or
                the line cannot be written; the put has ended.
        """
        try:
            filled = self._writer.commit()
        except UploadFilledError as error:
            self._refuse(PutRefusedError(HTTPStatus.CONFLICT, str(error)), error)
        except UploadNotFoundError as error:
            self._refuse(_put_not_found(), error)
        except (sqlite3.Error, OSError) as error:
            self._refuse(_put_store_failed(), error)
        self._end()
        upload = {"id": filled.upload_id, "bytes": filled.size, "sha256": filled.sha256}
        self._write_line(self._call.upload_line(self._owner, upload))
        return {
            "upload_id": filled.upload_id,
            "bytes": filled.size,
            "sha256": filled.sha256,
            "expires_at": filled.expires_at.isoformat(),
        }

    def abort(self) -> NoReturn:
        """End the put for a request that ended before its body did.

        Raises:
            PutRefusedError: always.
        """
        self._discard()
        self._refuse(
            PutRefusedError(HTTPStatus.BAD_REQUEST, _PUT_CUT_OFF_REFUSAL), None
        )

    def close(self) -> None:
        """End the put with no line, if it has not ended, discarding its body.

        A request cut by cancellation ends its put this way, so the upload
        takes the next PUT.
        """
        if not self._ended:
            self._discard()
            self._end()

    def _discard(self) -> None:
        """Remove the body's temporary file, even when its file cannot close."""
        # The body is thrown away, so bytes a failed close could not flush are
        # lost to no one; the writer removes the file all the same.
        with contextlib.suppress(OSError):
            self._writer.abort()

    def _end(self) -> None:
        self._ended = True
        self._release()

    def _refuse(self, error: PutRefusedError, cause: BaseException | None) -> NoReturn:
        """End the put, audit it as refused with error, then raise error.

        Raises:
            PutRefusedError: always, from cause; the audit refusal when the
                line cannot be written.
        """
        self._end()
        self._write_line(self._call.refusal_line(self._owner, str(error)))
        raise error from cause


class ProxyTool(Tool):
    """A tool of the proxy; its run hands each call to the gateway."""

    _gateway: CallGateway = PrivateAttr()

    @classmethod
    def of(
        cls,
        gateway: CallGateway,
        name: str,
        schema: Mapping[str, object],
        description: str | None = None,
    ) -> Self:
        """Return the tool name, taking schema as its input, that calls gateway."""
        tool = cls(
            name=name,
            description=description,
            parameters=dict(schema),
            output_schema=None,
        )
        tool._gateway = gateway
        return tool

    async def run(self, arguments: dict[str, object]) -> ToolResult:
        """Run the call on a worker thread and return its reply as a result.

        The request's headers and base URL are read here, on the event loop.

        Raises:
            ToolError: the proxy refuses the call; its text is REFUSAL_PREFIX
                followed by the refusal.
        """
        request = get_http_request()
        authorization = request.headers.get(_AUTHORIZATION_HEADER)
        try:
            reply = await to_thread.run_sync(
                self._gateway.call,
                authorization,
                self.name,
                arguments,
                str(request.base_url),
            )
        except CallRefusedError as error:
            raise ToolError(REFUSAL_PREFIX + str(error)) from error
        content = dict(reply)
        return ToolResult(
            content=json.dumps(content, separators=(",", ":")),
            structured_content=content,
        )


class ScopedTools(Provider):
    """Lists each request's token's tools, and resolves every name to a tool."""

    def __init__(self, gateway: CallGateway) -> None:
        """List and call through gateway."""
        super().__init__()
        self._gateway = gateway

    async def _list_tools(self) -> Sequence[Tool]:
        """Return the tools the request's bearer token lists.

        FastMCP also lists at startup, outside any request; that list is empty.
        """
        try:
            request = get_http_request()
        except RuntimeError:
            return []
        specs = await to_thread.run_sync(
            self._gateway.list_tools, request.headers.get(_AUTHORIZATION_HEADER)
        )
        return [
            ProxyTool.of(self._gateway, spec.name, spec.input_schema, spec.description)
            for spec in specs
        ]

    async def _get_tool(
        self, name: str, version: VersionSpec | None = None
    ) -> Tool | None:
        """Return a tool for every name, so every call reaches the gateway."""
        return ProxyTool.of(self._gateway, name, {"type": "object"})


def build_app(gateway: CallGateway) -> StarletteWithLifespan:
    """Return the ASGI app serving gateway's tools at /mcp, and each upload's PUT."""
    server = FastMCP(
        _SERVER_NAME,
        providers=[ScopedTools(gateway)],
        dereference_schemas=False,
        mask_error_details=True,
    )

    @server.custom_route("/" + _UPLOAD_PATH, methods=["PUT"])
    async def put_upload(request: Request) -> Response:
        return await _put_upload(gateway, request)

    return server.http_app(path=_MCP_PATH)


async def _put_upload(gateway: CallGateway, request: Request) -> Response:
    """Answer one PUT to an upload URL: 201 with the stored file, or a refusal.

    A refusal's body is REFUSAL_PREFIX, the refusal, and a newline.
    """
    declared = request.headers.get(_CONTENT_LENGTH_HEADER)
    try:
        put = await to_thread.run_sync(
            gateway.open_put,
            request.path_params["upload_id"],
            request.path_params["secret"],
            None if declared is None else int(declared),
        )
        reply = await _fill(put, request)
    except PutRefusedError as error:
        return PlainTextResponse(f"{REFUSAL_PREFIX}{error}\n", error.status)
    return JSONResponse(reply, HTTPStatus.CREATED)


async def _fill(put: UploadPut, request: Request) -> Mapping[str, object]:
    """Stream the request's body into put, commit it, and return the answer's body.

    The body is read on the event loop, and each chunk written on a worker
    thread. Any other way out of the body, cancellation included, closes
    the put.

    Raises:
        PutRefusedError: the put is refused; a request that ends before its
            body does is always refused.
    """
    try:
        async for chunk in request.stream():
            await to_thread.run_sync(put.write, chunk)
    except ClientDisconnect:
        await to_thread.run_sync(put.abort)
    except BaseException:
        put.close()
        raise
    return await to_thread.run_sync(put.commit)


def snapshot_builder(
    config_path: Path, credentials: CredentialStore, client: DockerClient
) -> Callable[[], Snapshot]:
    """Return a build of config_path's snapshot, loading manifests through client.

    Each build reads the credential names afresh.
    """

    def build() -> Snapshot:
        return build_snapshot(
            config_path,
            credentials.names(),
            lambda reference: plugins.load_manifest(client, reference),
        )

    return build


class Instance:
    """One proxy instance's running parts, and the app serving its MCP surface."""

    def __init__(
        self,
        app: StarletteWithLifespan,
        control: ControlServer,
        sweepers: tuple[OverflowSweeper, UploadSweeper],
        audit: AuditWriter,
        removed_cages: tuple[str, ...],
        warnings: tuple[str, ...],
    ) -> None:
        """Hold the app, the left cages removed, the warnings, and what close stops."""
        self.app = app
        self.removed_cages = removed_cages
        self.warnings = warnings
        self._control = control
        self._sweepers = sweepers
        self._audit = audit

    @classmethod
    def start(cls, state_dir: Path, config_path: Path, client: DockerClient) -> Self:
        """Open the stores under state_dir, then start the config and its servers.

        The order is the stores, the verifier, the daemon's limits, the left
        cages, the live config, the control socket, the overflow sweeper, and
        the upload sweeper. The upload sweeper's start sweep removes every
        temporary upload file before it returns, so before the app serves.
        The verifier step pulls a verifier pinned by digest when the daemon
        lacks it. The left-cages step force-removes every cage an earlier
        instance left on the daemon, and the instance holds the name of each
        cage it removed. The instance holds one cache of provided values, and
        each reload drops every value whose definition it changed. The
        control socket serves reloads of the live config and the gateway's
        checks. A step that fails closes what the steps before it started,
        then its error propagates. The instance's warnings are one for each
        cage limit the daemon cannot enforce, then one for each left cage that
        could not be removed, then those of the first snapshot.

        Raises:
            PluginImageError: a verifier pinned by digest cannot be looked up
                or pulled.
            CageFailedError: the left cages cannot be listed.
            RunnerError: the daemon's info cannot be read.
            ProxyError: the audit log cannot be prepared, the config cannot be
                built, its egress cannot be made ready, or the control socket
                cannot be bound.
        """
        tokens = TokenStore(state_dir / "tokens.sqlite3")
        credentials = CredentialStore(state_dir / "credentials")
        uploads = UploadStore(state_dir, _utc_now)
        audit = AuditWriter(state_dir / "audit")
        build = snapshot_builder(config_path, credentials, client)
        with contextlib.ExitStack() as started:
            started.callback(audit.close)
            ensure_verifier(client)
            daemon_warnings = limit_warnings(client)
            removal = remove_left_cages(client)
            runner = CageRunner(client, credentials, CageLimiter())
            provided = ProvidedCredentials(runner, audit, _utc_now)
            live = LiveConfig.start(
                build,
                EgressProxies(client, state_dir / "egress"),
                on_reload=provided.retain,
            )
            gateway = CallGateway(
                tokens,
                live,
                runner,
                provided,
                SelfCheck(client, credentials, runner, uploads.directory),
                audit,
                uploads,
                _utc_now,
            )
            control = ControlServer(
                state_dir / CONTROL_SOCKET_NAME, live, build, gateway.check_scopes
            )
            control.start()
            started.callback(control.close)
            sweeper = OverflowSweeper(
                lambda: live.current.config.overflow_dir, _utc_now
            )
            sweeper.start()
            started.callback(sweeper.stop)
            upload_sweeper = UploadSweeper(uploads)
            upload_sweeper.start()
            started.callback(upload_sweeper.stop)
            instance = cls(
                build_app(gateway),
                control,
                (sweeper, upload_sweeper),
                audit,
                removal.removed,
                (*daemon_warnings, *removal.warnings, *live.current.warnings),
            )
            started.pop_all()
        return instance

    def close(self) -> None:
        """Close the control socket, stop the sweepers, and close the audit writer."""
        self._control.close()
        for sweeper in self._sweepers:
            sweeper.stop()
        self._audit.close()


class UploadSecretRedactor(logging.Filter):
    """Replace the secret in an upload route's path on a uvicorn access record."""

    _ROUTE = re.compile(
        "^/"
        + _UPLOAD_PATH.format_map({"upload_id": "(?P<id>[^/?]+)", "secret": "[^/?]+"})
    )
    _REDACTED = "/" + _UPLOAD_PATH.format_map(
        {"upload_id": r"\g<id>", "secret": "[redacted]"}
    )
    _PATH_INDEX = 2

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the path argument of a record that names the upload route."""
        args = record.args
        if isinstance(args, tuple) and len(args) > self._PATH_INDEX:
            path = args[self._PATH_INDEX]
            if isinstance(path, str):
                redacted = self._ROUTE.sub(self._REDACTED, path, count=1)
                record.args = (
                    *args[: self._PATH_INDEX],
                    redacted,
                    *args[self._PATH_INDEX + 1 :],
                )
        return True


class _Server(uvicorn.Server):
    """A uvicorn server that stops on SIGINT or SIGTERM and re-raises neither.

    uvicorn's own capture_signals re-raises each signal it caught once the
    server has shut down, which ends the process before its instance closes.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """On the main thread, route SIGINT and SIGTERM to handle_exit, then restore."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = {
            handled: signal.signal(handled, self.handle_exit)
            for handled in _HANDLED_SIGNALS
        }
        try:
            yield
        finally:
            for handled, handler in previous.items():
                signal.signal(handled, handler)


def _utc_now() -> datetime:
    return datetime.now(UTC)

"""The two script actions, and run_script, which turns their errors into results.

A create that fails after it names its branch deletes the branch by name, by
the same path branch_delete takes, so a branch whose create answer never
arrived is deleted too.
"""

import json
import os
import re
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TypedDict
from urllib.parse import unquote, urlsplit

from neon_plugin import api, settings
from neon_plugin.errors import ApiError, RefusalError
from neon_plugin.settings import Settings

REFUSAL_EXIT = 2
FAILURE_EXIT = 1
REFUSAL_PREFIX = "neon plugin refused: "
CREATE_SECONDS = 200
CLEANUP_SECONDS = 60
DELETE_SECONDS = 90
POLL_SECONDS = 1
NOT_FOUND = 404
NAME_TIME_FORMAT = "%Y%m%dt%H%M%Sz"
NAME_AFTER_PREFIX = re.compile(r"-[0-9]{8}t[0-9]{6}z-[0-9a-f]{6}")
EXPIRES_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Tuples, not sets: a status from an answer may be any JSON value, and a list
# or an object cannot be hashed.
OPERATION_DONE = ("finished", "skipped")
OPERATION_FAILED = ("failed", "error", "cancelled")
ENV_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
# Under the agent's tree the default ACL replaces the umask, and the group bits
# become the ACL mask: 0o640 keeps the agent's read, where 0o600 would mask it.
ENV_FILE_MODE = 0o640
URI_CHARACTERS_THE_ENV_FILE_CANNOT_CARRY = frozenset("'\r\n\0")

wall_clock = partial(datetime.now, UTC)
token_hex = secrets.token_hex


class DeleteInput(TypedDict):
    name: str


def branch_create(
    arguments: Mapping[str, object], grant: Settings
) -> dict[str, object]:
    """Create a branch, write its connection URI to its env file, and return it.

    Raises:
        ApiError: a step failed. The reason ends with how the cleanup went.
    """
    deadline = api.clock() + CREATE_SECONDS
    created_at = wall_clock()
    name = branch_name(grant.branch_prefix, created_at)
    expires_at = (created_at + grant.branch_ttl).strftime(EXPIRES_AT_FORMAT)
    env_file = grant.root / f"{name}.env"
    try:
        branch_id = _post_branch(grant, name, expires_at, deadline)
        uri = _branch_uri(grant, branch_id, deadline)
        _write_env_file(env_file, uri)
    except (ApiError, OSError) as failure:
        raise ApiError(f"{failure}{_clean_up(grant, name, expires_at)}") from failure
    return {
        "branch": {
            "name": name,
            "id": branch_id,
            "expires_at": expires_at,
            "env_file": str(env_file),
        }
    }


def branch_name(prefix: str, created_at: datetime) -> str:
    """Return a new branch name under prefix, stamped with created_at."""
    return f"{prefix}-{created_at.strftime(NAME_TIME_FORMAT)}-{token_hex(3)}"


def is_branch_name(name: str, prefix: str) -> bool:
    """Return whether name is of the form branch_name builds under prefix."""
    return name.startswith(prefix) and bool(
        NAME_AFTER_PREFIX.fullmatch(name, len(prefix))
    )


def _post_branch(grant: Settings, name: str, expires_at: str, deadline: float) -> str:
    """Create the branch name from the grant's parent, and return its id once ready.

    Raises:
        ApiError: the create failed, answered an unsafe id, or an operation
            it scheduled failed or was not done by deadline.
    """
    path = f"/projects/{grant.project_id}/branches"
    answer = api.request(
        "POST",
        path,
        deadline=deadline,
        body={
            "branch": {
                "parent_id": grant.parent_branch_id,
                "name": name,
                "expires_at": expires_at,
            },
            "endpoints": [{"type": "read_write"}],
        },
    )
    branch_id = api.safe_path_segment(_member(answer, "branch", "id"))
    _wait_for_operations(grant.project_id, f"POST {path}", answer, deadline)
    return branch_id


def _branch_uri(grant: Settings, branch_id: str, deadline: float) -> str:
    """Reset the role's password on branch_id, and return the URI that holds it.

    Raises:
        ApiError: the reset or the read failed, or the URI does not hold the
            password the reset set.
    """
    password = _reset_password(grant, branch_id, deadline)
    path = f"/projects/{grant.project_id}/connection_uri"
    answer = api.request(
        "GET",
        path,
        deadline=deadline,
        query={
            "branch_id": branch_id,
            "database_name": grant.database_name,
            "role_name": grant.role_name,
        },
    )
    uri = answer.get("uri")
    if not isinstance(uri, str):
        raise ApiError(f"GET {path} answered no uri")
    _check_password(uri, password)
    return uri


def _reset_password(grant: Settings, branch_id: str, deadline: float) -> str:
    """Reset the role's password on branch_id only, and return it once it holds.

    Raises:
        ApiError: the reset failed, answered no password, or an operation it
            scheduled failed or was not done by deadline.
    """
    path = (
        f"/projects/{grant.project_id}/branches/{branch_id}"
        f"/roles/{grant.role_name}/reset_password"
    )
    answer = api.request("POST", path, deadline=deadline)
    password = _member(answer, "role", "password")
    if not isinstance(password, str) or not password:
        raise ApiError(f"POST {path} answered no role password")
    _wait_for_operations(grant.project_id, f"POST {path}", answer, deadline)
    return password


def _check_password(uri: str, password: str) -> None:
    """Check that uri's password, percent-decoded, is password.

    Neither reason quotes uri, which holds a password.

    Raises:
        ApiError: uri does not split as a URL, or holds another password.
    """
    try:
        quoted = urlsplit(uri).password
    except ValueError:
        raise ApiError("the connection URI is not a URL") from None
    if quoted is None or unquote(quoted) != password:
        raise ApiError("the connection URI's password is not the one the reset set")


def _write_env_file(path: Path, uri: str) -> None:
    """Write uri to a new file at path, as one single-quoted DATABASE_URL line.

    A file the write creates and cannot finish is removed.

    Raises:
        ApiError: uri holds a character the single quotes cannot carry.
        OSError: path exists or is a link, or the write failed.
    """
    if URI_CHARACTERS_THE_ENV_FILE_CANNOT_CARRY.intersection(uri):
        raise ApiError(
            "the connection URI holds a quote, a CR, an LF, or a NUL, which the "
            "env file cannot carry"
        )
    descriptor = os.open(path, ENV_FILE_FLAGS, ENV_FILE_MODE)
    try:
        with os.fdopen(descriptor, "wb") as env_file:
            env_file.write(f"DATABASE_URL='{uri}'\n".encode())
    except OSError:
        path.unlink()
        raise


def _wait_for_operations(
    project_id: str, label: str, answer: Mapping[str, object], deadline: float
) -> None:
    """Wait until each operation answer lists is done.

    Raises:
        ApiError: answer's operations are not a list, or an operation failed,
            was not done by deadline, or could not be read.
    """
    operations = answer.get("operations", [])
    if not isinstance(operations, list):
        raise ApiError(f"{label} answered operations that are not a list")
    for operation in operations:
        _wait_for_operation(project_id, operation, deadline)


def _wait_for_operation(project_id: str, operation: object, deadline: float) -> None:
    """Poll operation once a second until its status is done.

    Raises:
        ApiError: the operation's id is unsafe in a path, it ended in a
            failure status, it was not done by deadline, or a poll failed or
            answered no status.
    """
    operation_id = api.safe_path_segment(_member(operation, "id"))
    action = _member(operation, "action")
    status = _member(operation, "status")
    path = f"/projects/{project_id}/operations/{operation_id}"
    while status not in OPERATION_DONE:
        if status in OPERATION_FAILED:
            raise ApiError(f"operation {operation_id} ({action}) ended {status}")
        if api.clock() + POLL_SECONDS >= deadline:
            raise ApiError(
                f"operation {operation_id} ({action}) was still {status} "
                "at its deadline"
            )
        api.sleep(POLL_SECONDS)
        answer = api.request("GET", path, deadline=deadline)
        status = _member(answer, "operation", "status")
        if not isinstance(status, str):
            raise ApiError(f"GET {path} answered no operation status")


def _clean_up(grant: Settings, name: str, expires_at: str) -> str:
    """Delete the branch name under a deadline of its own, and say how it went."""
    try:
        deleted = _delete_by_name(grant, name, api.clock() + CLEANUP_SECONDS)
    except ApiError as failure:
        return (
            f"; deleting the branch failed too: {failure}"
            f"; Neon deletes it at {expires_at}"
        )
    if deleted:
        return f"; the branch {name} was deleted"
    return f"; no branch {name} was found to delete"


def branch_delete(arguments: DeleteInput, grant: Settings) -> dict[str, object]:
    """Delete the branch arguments name, and remove its env file.

    Raises:
        RefusalError: the name is not a branch name under the grant's prefix.
        ApiError: the list or the delete failed, or two branches have the name.
        OSError: the env file is there and cannot be removed.
    """
    name = arguments["name"]
    if not is_branch_name(name, grant.branch_prefix):
        raise RefusalError(
            f"{name!r} is not a branch name under prefix {grant.branch_prefix!r}"
        )
    deleted = _delete_by_name(grant, name, api.clock() + DELETE_SECONDS)
    (grant.root / f"{name}.env").unlink(missing_ok=True)
    return {"name": name, "deleted": deleted}


def _delete_by_name(grant: Settings, name: str, deadline: float) -> bool:
    """Delete the one branch named name, and return whether one was deleted.

    The delete's operations are not waited for. A branch that answers 404 to
    the delete is already gone.

    Raises:
        ApiError: the list or the delete failed, the list answered no
            branches list, or more than one branch has the name.
    """
    path = f"/projects/{grant.project_id}/branches"
    answer = api.request("GET", path, deadline=deadline, query={"search": name})
    branches = answer.get("branches")
    if not isinstance(branches, list):
        raise ApiError(f"GET {path} answered branches that are not a list")
    matches = [branch for branch in branches if _member(branch, "name") == name]
    if not matches:
        return False
    if len(matches) > 1:
        raise ApiError(f"{len(matches)} branches are named {name!r}")
    branch_id = api.safe_path_segment(_member(matches[0], "id"))
    try:
        api.request("DELETE", f"{path}/{branch_id}", deadline=deadline)
    except ApiError as failure:
        if failure.status == NOT_FOUND:
            return False
        raise
    return True


def _member(value: object, *keys: str) -> object:
    """Return the value at keys in nested JSON objects, or None where one is absent."""
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


ACTIONS: Mapping[str, Callable[..., dict[str, object]]] = {
    "branch_create": branch_create,
    "branch_delete": branch_delete,
}


def run_script(name: str, stdin: bytes) -> dict[str, object]:
    """Run the script action name on the JSON input stdin holds, and return its result.

    A refusal is exit code 2, and a failed request or file operation exit
    code 1, each with no stdout and its reason on stderr. A success is exit
    code 0 with the action's data members.
    """
    arguments = json.loads(stdin)
    try:
        grant = settings.load(os.environ)
        data = ACTIONS[name](arguments, grant)
    except RefusalError as refusal:
        return _result(REFUSAL_EXIT, f"{REFUSAL_PREFIX}{refusal}\n")
    except (ApiError, OSError) as failure:
        return _result(FAILURE_EXIT, f"{failure}\n")
    return {**_result(0, ""), **data}


def _result(exit_code: int, stderr: str) -> dict[str, object]:
    """Return a result with exit_code, no stdout, and stderr."""
    return {"exit_code": exit_code, "stdout": "", "stderr": stderr}

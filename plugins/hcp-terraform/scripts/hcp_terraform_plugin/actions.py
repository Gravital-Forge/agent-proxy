"""The script actions, and run_script, which turns their errors into results.

Every action reads the workspace list first. An action that takes a run ID
reads only the run and its workspace before it checks that workspace.
"""

import json
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from time import monotonic, sleep, time
from typing import NotRequired, TypedDict, TypeGuard

from hcp_terraform_plugin import api, workspaces
from hcp_terraform_plugin.errors import ApiError, RefusalError
from hcp_terraform_plugin.workspaces import WorkspaceEntry

REFUSAL_EXIT = 2
FAILURE_EXIT = 1
REFUSAL_PREFIX = "hcp-terraform plugin refused: "
WORKSPACE_PAGE_SIZE = 100
DEFAULT_RUN_LIMIT = 20
RUN_OPERATIONS = "plan_only,plan_and_apply,save_plan,refresh_only,destroy,empty_apply"
NOT_FOUND = 404
NO_CONTENT = 204
RESOURCE_CAP = 500
NO_OP_ACTIONS = ["no-op"]
PLAN_JSON_NOT_READY = "the plan JSON is not ready: the plan has not finished"
PLAN_JSON_NOT_AN_OBJECT = "the plan JSON is not a JSON object"
RESOURCE_CHANGES_NOT_A_LIST = "the plan JSON's resource_changes is not a list"
DEFAULT_WAIT_SECONDS = 300
POLL_SECONDS = 15
MAX_POLL_FAILURES = 5
SUCCEEDED_STATUSES = frozenset({"applied", "planned_and_finished", "planned_and_saved"})
FAILED_STATUSES = frozenset(
    {"errored", "discarded", "canceled", "force_canceled", "policy_soft_failed"}
)
FINAL_STATUSES = SUCCEEDED_STATUSES | FAILED_STATUSES
SEEN_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class RunListInput(TypedDict):
    organization: str
    workspace: str
    limit: NotRequired[int]


class RunInput(TypedDict):
    run_id: str


class RunWaitInput(TypedDict):
    run_id: str
    wait_seconds: NotRequired[int]


def workspace_list(
    arguments: Mapping[str, object], entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return every workspace entries allow, across the organizations they name."""
    allowed = []
    for organization in workspaces.organizations(entries):
        for workspace in _organization_workspaces(organization):
            name = _member(workspace, "attributes", "name")
            if isinstance(name, str) and workspaces.is_allowed(
                organization, name, entries
            ):
                allowed.append(
                    {
                        "organization": organization,
                        "name": name,
                        "id": _member(workspace, "id"),
                        "current_run_id": _member(
                            workspace, "relationships", "current-run", "data", "id"
                        ),
                    }
                )
    return {"workspaces": allowed}


def _organization_workspaces(organization: str) -> Iterator[object]:
    """Yield each workspace of organization, page by page.

    Raises:
        ApiError: a read failed, a page holds no data list, or a page's
            next-page is not a later page number.
    """
    path = f"/organizations/{organization}/workspaces"
    page = 1
    while True:
        answer = api.get_json(
            path, {"page[size]": str(WORKSPACE_PAGE_SIZE), "page[number]": str(page)}
        )
        yield from _data_items(path, answer)
        next_page = _member(answer, "meta", "pagination", "next-page")
        if next_page is None:
            return
        if not isinstance(next_page, int) or next_page <= page:
            raise ApiError(
                f"GET {path} answered next-page {next_page!r}, not a page after {page}"
            )
        page = next_page


def run_list(
    arguments: RunListInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return the runs of the workspace arguments name, newest first."""
    organization = arguments["organization"]
    name = arguments["workspace"]
    workspaces.check_workspace(organization, name, entries)
    workspace = api.get_json(f"/organizations/{organization}/workspaces/{name}")
    workspace_id = api.safe_id(_member(workspace, "data", "id"))
    path = f"/workspaces/{workspace_id}/runs"
    limit = arguments.get("limit", DEFAULT_RUN_LIMIT)
    answer = api.get_json(
        path, {"page[size]": str(limit), "filter[operation]": RUN_OPERATIONS}
    )
    return {"runs": [_run_summary(run) for run in _data_items(path, answer)]}


def _run_summary(run: object) -> dict[str, object]:
    """Return the fields run_list gives for run."""
    return {
        "id": _member(run, "id"),
        "status": _member(run, "attributes", "status"),
        "created_at": _member(run, "attributes", "created-at"),
        "source": _member(run, "attributes", "source"),
        "message": _member(run, "attributes", "message"),
        "plan_only": _member(run, "attributes", "plan-only"),
        "has_changes": _member(run, "attributes", "has-changes"),
    }


def run_view(
    arguments: RunInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return the run arguments name: its status, workspace, commit, plan, and apply."""
    run, workspace = _allowed_run(arguments["run_id"], entries)
    plan = _related(run, "plan", "plans")
    apply = _related(run, "apply", "applies")
    commit = _commit(run)
    return {
        "run": {
            "id": _member(run, "id"),
            "status": _member(run, "attributes", "status"),
            "status_timestamps": _member(run, "attributes", "status-timestamps"),
            "workspace": workspace,
            "commit": commit,
            "plan": _plan_summary(plan),
            "apply": _apply_summary(apply),
        }
    }


def _plan_summary(plan: object) -> dict[str, object] | None:
    """Return the fields run_view gives for plan, or None when there is none."""
    if plan is None:
        return None
    return {
        "id": _member(plan, "id"),
        "status": _member(plan, "attributes", "status"),
        "resource_additions": _member(plan, "attributes", "resource-additions"),
        "resource_changes": _member(plan, "attributes", "resource-changes"),
        "resource_destructions": _member(plan, "attributes", "resource-destructions"),
    }


def _apply_summary(apply: object) -> dict[str, object] | None:
    """Return the fields run_view gives for apply, or None when there is none."""
    if apply is None:
        return None
    return {
        "id": _member(apply, "id"),
        "status": _member(apply, "attributes", "status"),
    }


def _commit(run: object) -> dict[str, object] | None:
    """Return the commit that triggered run, or None when no commit did.

    Raises:
        ApiError: the ingress attributes read failed other than with a 404.
    """
    version_id = _member(run, "relationships", "configuration-version", "data", "id")
    if version_id is None:
        return None
    path = f"/configuration-versions/{api.safe_id(version_id)}/ingress-attributes"
    try:
        answer = api.get_json(path)
    except ApiError as failure:
        if failure.status == NOT_FOUND:
            return None
        raise
    return {
        "sha": _member(answer, "data", "attributes", "commit-sha"),
        "branch": _member(answer, "data", "attributes", "branch"),
        "url": _member(answer, "data", "attributes", "commit-url"),
    }


def plan_log(
    arguments: RunInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return the log of the plan of the run arguments name."""
    return _log(arguments["run_id"], entries, "plan", "plans")


def apply_log(
    arguments: RunInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return the log of the apply of the run arguments name."""
    return _log(arguments["run_id"], entries, "apply", "applies")


def _log(
    run_id: str, entries: Sequence[WorkspaceEntry], relationship: str, collection: str
) -> dict[str, object]:
    """Return the log of the plan or apply that run_id's relationship names.

    Raises:
        RefusalError: entries do not allow the run's workspace, or the
            log-read-url is off the log host.
        ApiError: a read failed, or the run has no such object or no
            log-read-url yet.
    """
    run, _workspace = _allowed_run(run_id, entries)
    related = _related(run, relationship, collection)
    url = _member(related, "attributes", "log-read-url")
    if not isinstance(url, str):
        raise ApiError(f"run {run_id!r} has no {relationship} log yet")
    return {"log": api.get_log(url)}


def plan_summary(
    arguments: RunInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Return the counts of the plan of the run arguments name, and what changes.

    Raises:
        RefusalError: entries do not allow the run's workspace, or the plan
            JSON's download URL is off the download host.
        ApiError: a read of the run, its workspace, or its plan failed, or
            the run has no plan yet.
    """
    run_id = arguments["run_id"]
    run, _workspace = _allowed_run(run_id, entries)
    plan = _related(run, "plan", "plans")
    if plan is None:
        raise ApiError(f"run {run_id!r} has no plan yet")
    return {
        "summary": {
            "run_id": _member(run, "id"),
            "run_status": _member(run, "attributes", "status"),
            "plan_status": _member(plan, "attributes", "status"),
            "resource_additions": _member(plan, "attributes", "resource-additions"),
            "resource_changes": _member(plan, "attributes", "resource-changes"),
            "resource_destructions": _member(
                plan, "attributes", "resource-destructions"
            ),
            "has_changes": _member(plan, "attributes", "has-changes"),
            **_plan_resources(plan),
        }
    }


def _plan_resources(plan: object) -> dict[str, object]:
    """Return the resources plan's JSON changes, or why they are unavailable.

    Raises:
        RefusalError: the plan JSON's download URL is off the download host.
    """
    try:
        plan_id = api.safe_id(_member(plan, "id"))
        location = api.get_redirect(f"/plans/{plan_id}/json-output-redacted")
        body = api.get_download(location)
    except ApiError as failure:
        if failure.status == NO_CONTENT:
            return _resources_unavailable(PLAN_JSON_NOT_READY)
        return _resources_unavailable(str(failure))
    return _changing_resources(body)


def _changing_resources(body: bytes) -> dict[str, object]:
    """Return the address and actions of each resource the plan JSON body changes.

    The decoded document holds the plan's values, secrets among them, so it
    never leaves this function: only addresses and action lists do.
    """
    try:
        document = json.loads(body)
    except ValueError:
        document = None
    if not isinstance(document, dict):
        return _resources_unavailable(PLAN_JSON_NOT_AN_OBJECT)
    changes = document.get("resource_changes", [])
    if not isinstance(changes, list):
        return _resources_unavailable(RESOURCE_CHANGES_NOT_A_LIST)
    resources = []
    for change in changes:
        address = _member(change, "address")
        actions = _member(change, "change", "actions")
        if (
            isinstance(address, str)
            and _is_string_list(actions)
            and actions != NO_OP_ACTIONS
        ):
            resources.append({"address": address, "actions": actions})
    reduced: dict[str, object] = {
        "resources": resources[:RESOURCE_CAP],
        "resources_unavailable": None,
    }
    if len(resources) > RESOURCE_CAP:
        reduced["truncated"] = True
    return reduced


def _resources_unavailable(reason: str) -> dict[str, object]:
    """Return null resources, with reason as why."""
    return {"resources": None, "resources_unavailable": reason}


def _is_string_list(value: object) -> TypeGuard[list[str]]:
    """Return whether value is a list of strings."""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def run_wait(
    arguments: RunWaitInput, entries: Sequence[WorkspaceEntry]
) -> dict[str, object]:
    """Poll the run arguments name until its status is final or the wait runs out.

    Raises:
        RefusalError: entries do not allow the run's workspace.
        ApiError: the first read failed or answered no status, or
            MAX_POLL_FAILURES later polls failed in a row.
    """
    run_id = arguments["run_id"]
    deadline = monotonic() + arguments.get("wait_seconds", DEFAULT_WAIT_SECONDS)
    run, _workspace = _allowed_run(run_id, entries)
    status = _run_status(run_id, run)
    changes = [_status_seen(status)]
    failures = 0
    while status not in FINAL_STATUSES:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        sleep(min(POLL_SECONDS, remaining))
        try:
            polled = _poll_status(run_id)
        except ApiError as failure:
            failures += 1
            if failures == MAX_POLL_FAILURES:
                raise ApiError(
                    f"{MAX_POLL_FAILURES} polls of run {run_id!r} failed in a row; "
                    f"the last: {failure}"
                ) from failure
            continue
        failures = 0
        if polled != status:
            status = polled
            changes.append(_status_seen(status))
    final = status in FINAL_STATUSES
    return {
        "run": {
            "id": _member(run, "id"),
            "status": status,
            "final": final,
            "succeeded": status in SUCCEEDED_STATUSES if final else None,
            "changes": changes,
        }
    }


def _poll_status(run_id: str) -> str:
    """Return the status of the run run_id names.

    Raises:
        ApiError: the read failed, or answered no status.
    """
    return _run_status(
        run_id, _member(api.get_json(f"/runs/{api.safe_id(run_id)}"), "data")
    )


def _run_status(run_id: str, run: object) -> str:
    """Return run's status, run being the run run_id names.

    Raises:
        ApiError: run holds no status string.
    """
    status = _member(run, "attributes", "status")
    if not isinstance(status, str):
        raise ApiError(f"GET /runs/{run_id} answered no status")
    return status


def _status_seen(status: str) -> dict[str, object]:
    """Return status, with the time it is seen."""
    seen_at = datetime.fromtimestamp(time(), UTC).strftime(SEEN_AT_FORMAT)
    return {"status": status, "seen_at": seen_at}


def _allowed_run(run_id: str, entries: Sequence[WorkspaceEntry]) -> tuple[object, str]:
    """Return the run run_id names, and its workspace as organization/name.

    Only the run and its workspace are read before entries are checked.

    Raises:
        RefusalError: entries do not allow the run's workspace.
        ApiError: a read failed, an ID is unsafe in a path, or the workspace
            answered no organization and name.
    """
    run = _member(api.get_json(f"/runs/{api.safe_id(run_id)}"), "data")
    workspace_id = api.safe_id(_member(run, "relationships", "workspace", "data", "id"))
    workspace = _member(api.get_json(f"/workspaces/{workspace_id}"), "data")
    organization = _member(workspace, "relationships", "organization", "data", "id")
    name = _member(workspace, "attributes", "name")
    if not (isinstance(organization, str) and isinstance(name, str)):
        raise ApiError(f"workspace {workspace_id!r} answered no organization and name")
    workspaces.check_workspace(organization, name, entries)
    return run, f"{organization}/{name}"


def _related(run: object, relationship: str, collection: str) -> object:
    """Return the object run's relationship names, or None when run names none.

    Raises:
        ApiError: the read failed, or the object's ID is unsafe in a path.
    """
    related_id = _member(run, "relationships", relationship, "data", "id")
    if related_id is None:
        return None
    return _member(api.get_json(f"/{collection}/{api.safe_id(related_id)}"), "data")


def _member(value: object, *keys: str) -> object:
    """Return the value at keys in nested JSON objects, or None where one is absent."""
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _data_items(path: str, answer: Mapping[str, object]) -> list[object]:
    """Return the data list of answer, the answer to GET path.

    Raises:
        ApiError: answer's data is not a list.
    """
    items = answer.get("data")
    if not isinstance(items, list):
        raise ApiError(f"GET {path} answered no data list")
    return items


ACTIONS: Mapping[str, Callable[..., dict[str, object]]] = {
    "workspace_list": workspace_list,
    "run_list": run_list,
    "run_view": run_view,
    "plan_log": plan_log,
    "apply_log": apply_log,
    "plan_summary": plan_summary,
    "run_wait": run_wait,
}


def run_script(name: str, stdin: bytes) -> dict[str, object]:
    """Run the script action name on the JSON input stdin holds, and return its result.

    A refusal is exit code 2 and an API failure exit code 1, each with no
    stdout and its reason on stderr. A success is exit code 0 with the
    action's data member.
    """
    arguments = json.loads(stdin)
    try:
        entries = workspaces.allowed_workspaces(os.environ)
        data = ACTIONS[name](arguments, entries)
    except RefusalError as refusal:
        return _result(REFUSAL_EXIT, f"{REFUSAL_PREFIX}{refusal}\n")
    except ApiError as failure:
        return _result(FAILURE_EXIT, f"{failure}\n")
    return {**_result(0, ""), **data}


def _result(exit_code: int, stderr: str) -> dict[str, object]:
    """Return a result with exit_code, no stdout, and stderr."""
    return {"exit_code": exit_code, "stdout": "", "stderr": stderr}

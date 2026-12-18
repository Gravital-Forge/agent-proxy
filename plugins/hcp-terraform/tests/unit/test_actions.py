import http.client
import json
from collections.abc import Mapping
from datetime import UTC, datetime

import pytest
from hcp_terraform_plugin import actions, api
from hcp_terraform_plugin.errors import ApiError, RefusalError

REFUSED_LIST = (
    "hcp-terraform plugin refused: HCP_TERRAFORM_WORKSPACES is not set or names "
    "no workspace; the grant's env sets it\n"
)
REFUSED_OTHER = (
    "hcp-terraform plugin refused: workspace 'o/other' is not in "
    "HCP_TERRAFORM_WORKSPACES\n"
)
OPERATIONS = "plan_only,plan_and_apply,save_plan,refresh_only,destroy,empty_apply"
FIRST_PAGE = {"page[size]": "100", "page[number]": "1"}
PLAN_LOG_URL = "https://archivist.terraform.io/v1/object/plan-log"
APPLY_LOG_URL = "https://archivist.terraform.io/v1/object/apply-log"
INGRESS_PATH = "/configuration-versions/cv-1/ingress-attributes"
TIMESTAMPS = {"plan-queued-at": "2026-11-02T09:00:00+00:00"}
LOG_TEXT = "Terraform will perform the following actions:\n"
VALID_INPUTS: dict[str, dict[str, object]] = {
    "workspace_list": {},
    "run_list": {"organization": "o", "workspace": "listed"},
    "run_view": {"run_id": "run-1"},
    "plan_log": {"run_id": "run-1"},
    "apply_log": {"run_id": "run-1"},
    "plan_summary": {"run_id": "run-1"},
    "run_wait": {"run_id": "run-1"},
}
RUN_ACTIONS = ["run_view", "plan_log", "apply_log", "plan_summary", "run_wait"]
SECRET = "secret-token"
PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
JSON_OUTPUT_PATH = "/plans/plan-1/json-output-redacted"
DOWNLOAD_URL = "https://archivist.terraform.io/v1/object/SIGNED-PATH?sig=SIGNED-QUERY"
PLAN_SECRET = "plan-secret-value"
PLAN_COUNTS = {
    "run_id": "run-1",
    "run_status": "applied",
    "plan_status": "finished",
    "resource_additions": 1,
    "resource_changes": 2,
    "resource_destructions": 0,
    "has_changes": True,
}
WALL_START = datetime(2026, 12, 18, 10, 0, tzinfo=UTC).timestamp()
BLIP = ApiError("GET /runs/run-1 answered 502: down", status=502)

Query = tuple[tuple[str, str], ...]


class FakeApi:
    """Stands in for the api module's GETs, and records each request."""

    def __init__(self) -> None:
        """Start with no answers, queues, logs, redirects, downloads, or requests."""
        self.answers: dict[tuple[str, Query], dict[str, object] | ApiError] = {}
        self.queues: dict[str, list[dict[str, object] | ApiError]] = {}
        self.logs: dict[str, str | RefusalError] = {}
        self.redirects: dict[str, str | ApiError] = {}
        self.downloads: dict[str, bytes | ApiError | RefusalError] = {}
        self.requests: list[str] = []

    def answer(
        self,
        path: str,
        body: dict[str, object] | ApiError,
        query: Mapping[str, str] | None = None,
    ) -> None:
        """Answer GET path with query by body: a JSON object, or an error to raise."""
        self.answers[(path, _key(query))] = body

    def queue(self, path: str, *bodies: dict[str, object] | ApiError) -> None:
        """Answer each GET path with no query by the next of bodies, in order."""
        self.queues[path] = list(bodies)

    def get_json(
        self, path: str, query: Mapping[str, str] | None = None
    ) -> dict[str, object]:
        """Record path, then return or raise its answer, or fail with a 404.

        A queued answer comes before a fixed one, and each is given once.
        """
        self.requests.append(path)
        queued = self.queues.get(path) if query is None else None
        if queued:
            body = queued.pop(0)
        else:
            body = self.answers.get(
                (path, _key(query)),
                ApiError(f"GET {path} answered 404: no", status=404),
            )
        if isinstance(body, ApiError):
            raise body
        return body

    def get_log(self, url: str) -> str:
        """Record url, then return or raise its log."""
        self.requests.append(url)
        log = self.logs[url]
        if isinstance(log, RefusalError):
            raise log
        return log

    def get_redirect(self, path: str) -> str:
        """Record path, then return or raise its Location."""
        self.requests.append(path)
        location = self.redirects[path]
        if isinstance(location, ApiError):
            raise location
        return location

    def get_download(self, url: str) -> bytes:
        """Record url, then return or raise its body."""
        self.requests.append(url)
        body = self.downloads[url]
        if isinstance(body, ApiError | RefusalError):
            raise body
        return body


def _key(query: Mapping[str, str] | None) -> Query:
    return tuple(sorted((query or {}).items()))


def _ref(kind: str, related_id: str | None) -> dict[str, object]:
    return {"data": None if related_id is None else {"id": related_id, "type": kind}}


def _run(
    run_id: str = "run-1",
    workspace_id: str = "ws-listed",
    *,
    plan_id: str | None = "plan-1",
    apply_id: str | None = "apply-1",
    version_id: str | None = "cv-1",
    status: str | None = "applied",
) -> dict[str, object]:
    attributes: dict[str, object] = {"status-timestamps": TIMESTAMPS}
    if status is not None:
        attributes["status"] = status
    relationships: dict[str, object] = {"workspace": _ref("workspaces", workspace_id)}
    if plan_id is not None:
        relationships["plan"] = _ref("plans", plan_id)
    if apply_id is not None:
        relationships["apply"] = _ref("applies", apply_id)
    if version_id is not None:
        relationships["configuration-version"] = _ref(
            "configuration-versions", version_id
        )
    return {
        "data": {
            "id": run_id,
            "type": "runs",
            "attributes": attributes,
            "relationships": relationships,
        }
    }


def _workspace(
    workspace_id: str = "ws-listed", name: str = "listed"
) -> dict[str, object]:
    return {
        "data": {
            "id": workspace_id,
            "type": "workspaces",
            "attributes": {"name": name},
            "relationships": {"organization": _ref("organizations", "o")},
        }
    }


def _listed_workspace(
    workspace_id: str, name: str, current_run_id: str | None
) -> dict[str, object]:
    return {
        "id": workspace_id,
        "type": "workspaces",
        "attributes": {"name": name},
        "relationships": {"current-run": _ref("runs", current_run_id)},
    }


def _page(items: list[dict[str, object]], next_page: object) -> dict[str, object]:
    return {"data": items, "meta": {"pagination": {"next-page": next_page}}}


def _serve_listed_run(fake: FakeApi) -> None:
    fake.answer("/runs/run-1", _run())
    fake.answer("/workspaces/ws-listed", _workspace())
    fake.answer(
        "/plans/plan-1",
        {
            "data": {
                "id": "plan-1",
                "type": "plans",
                "attributes": {
                    "status": "finished",
                    "resource-additions": 1,
                    "resource-changes": 2,
                    "resource-destructions": 0,
                    "has-changes": True,
                    "log-read-url": PLAN_LOG_URL,
                },
            }
        },
    )
    fake.answer(
        "/applies/apply-1",
        {
            "data": {
                "id": "apply-1",
                "type": "applies",
                "attributes": {"status": "finished", "log-read-url": APPLY_LOG_URL},
            }
        },
    )
    fake.answer(
        INGRESS_PATH,
        {
            "data": {
                "id": "ia-1",
                "type": "ingress-attributes",
                "attributes": {
                    "commit-sha": "abc123",
                    "branch": "main",
                    "commit-url": "https://github.com/o/r/commit/abc123",
                },
            }
        },
    )


def _call(name: str, arguments: Mapping[str, object]) -> dict[str, object]:
    return actions.run_script(name, json.dumps(arguments).encode())


def _success(**data: object) -> dict[str, object]:
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def _failure(stderr: str) -> dict[str, object]:
    return {"exit_code": 1, "stdout": "", "stderr": stderr}


def _refusal(stderr: str) -> dict[str, object]:
    return {"exit_code": 2, "stdout": "", "stderr": stderr}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeApi:
    """Put a FakeApi in place of the HTTP layer, with o/listed as the workspace list."""
    fake_api = FakeApi()
    monkeypatch.setattr(api, "get_json", fake_api.get_json)
    monkeypatch.setattr(api, "get_log", fake_api.get_log)
    monkeypatch.setattr(api, "get_redirect", fake_api.get_redirect)
    monkeypatch.setattr(api, "get_download", fake_api.get_download)
    monkeypatch.setenv("HCP_TERRAFORM_WORKSPACES", "o/listed")
    return fake_api


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail every HTTPS connection, clear the proxies, and list o/listed.

    The real HTTP layer still builds each request, so a header the token
    cannot form fails here as it would on the network.
    """

    def refuse(_connection: http.client.HTTPSConnection) -> None:
        raise OSError("no network")

    monkeypatch.setattr(http.client.HTTPSConnection, "connect", refuse)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HCP_TERRAFORM_WORKSPACES", "o/listed")


def test_the_actions_are_the_reads_the_tests_drive() -> None:
    """ACTIONS names exactly the read actions VALID_INPUTS gives an input for."""
    assert set(actions.ACTIONS) == set(VALID_INPUTS)


@pytest.mark.parametrize("name", sorted(VALID_INPUTS))
def test_every_action_refuses_without_a_workspace_list_before_any_request(
    fake: FakeApi, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """An unset HCP_TERRAFORM_WORKSPACES is a refusal, and nothing is read."""
    monkeypatch.delenv("HCP_TERRAFORM_WORKSPACES")

    assert _call(name, VALID_INPUTS[name]) == _refusal(REFUSED_LIST)
    assert fake.requests == []


def test_an_api_error_becomes_exit_code_1(fake: FakeApi) -> None:
    """A failed read is exit code 1 with its reason on stderr."""
    assert _call("run_view", {"run_id": "run-1"}) == _failure(
        "GET /runs/run-1 answered 404: no\n"
    )


@pytest.mark.usefixtures("offline")
def test_a_token_with_a_trailing_newline_reaches_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token stored with a trailing newline is used, and no result quotes it."""
    monkeypatch.setenv("TFE_TOKEN", f"{SECRET}\n")

    result = _call("run_view", {"run_id": "run-abc"})

    assert result == _failure("GET /runs/run-abc failed: <urlopen error no network>\n")
    assert SECRET not in result["stderr"]


@pytest.mark.usefixtures("offline")
def test_a_token_that_could_split_a_header_is_refused_unquoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token holding CR LF is a refusal whose stderr does not quote it."""
    monkeypatch.setenv("TFE_TOKEN", f"{SECRET}\r\nX: y")

    result = _call("run_view", {"run_id": "run-abc"})

    assert result == _refusal(
        "hcp-terraform plugin refused: TFE_TOKEN holds a character that is not "
        "visible ASCII\n"
    )
    assert SECRET not in result["stderr"]


def test_workspace_list_pages_through_each_organization(
    fake: FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page of every named organization is read; only allowed ones return."""
    monkeypatch.setenv("HCP_TERRAFORM_WORKSPACES", "o/listed,o/also,p/*")
    fake.answer(
        "/organizations/o/workspaces",
        _page(
            [
                _listed_workspace("ws-listed", "listed", "run-1"),
                _listed_workspace("ws-other", "other", "run-2"),
            ],
            2,
        ),
        FIRST_PAGE,
    )
    fake.answer(
        "/organizations/o/workspaces",
        _page([_listed_workspace("ws-also", "also", None)], None),
        {"page[size]": "100", "page[number]": "2"},
    )
    fake.answer(
        "/organizations/p/workspaces",
        _page([_listed_workspace("ws-any", "any", "run-9")], None),
        FIRST_PAGE,
    )

    assert _call("workspace_list", {}) == _success(
        workspaces=[
            {
                "organization": "o",
                "name": "listed",
                "id": "ws-listed",
                "current_run_id": "run-1",
            },
            {
                "organization": "o",
                "name": "also",
                "id": "ws-also",
                "current_run_id": None,
            },
            {
                "organization": "p",
                "name": "any",
                "id": "ws-any",
                "current_run_id": "run-9",
            },
        ]
    )
    assert fake.requests == [
        "/organizations/o/workspaces",
        "/organizations/o/workspaces",
        "/organizations/p/workspaces",
    ]


@pytest.mark.parametrize("next_page", [1, 0, "2"])
def test_workspace_list_fails_on_a_next_page_that_does_not_advance(
    fake: FakeApi, next_page: object
) -> None:
    """A next-page that is not a later page number fails instead of looping."""
    fake.answer("/organizations/o/workspaces", _page([], next_page), FIRST_PAGE)

    assert _call("workspace_list", {}) == _failure(
        f"GET /organizations/o/workspaces answered next-page {next_page!r}, "
        "not a page after 1\n"
    )


def test_workspace_list_fails_on_an_answer_with_no_data_list(fake: FakeApi) -> None:
    """A page whose data is not a list fails."""
    fake.answer("/organizations/o/workspaces", {"data": {}}, FIRST_PAGE)

    assert _call("workspace_list", {}) == _failure(
        "GET /organizations/o/workspaces answered no data list\n"
    )


def test_run_list_returns_the_workspaces_runs_in_api_order(fake: FakeApi) -> None:
    """Each run's fields come from its attributes, null when absent."""
    fake.answer("/organizations/o/workspaces/listed", _workspace())
    fake.answer(
        "/workspaces/ws-listed/runs",
        {
            "data": [
                {
                    "id": "run-2",
                    "type": "runs",
                    "attributes": {
                        "status": "planned",
                        "created-at": "2026-11-02T09:00:00.000Z",
                        "source": "tfe-api",
                        "message": "Triggered via API",
                        "plan-only": True,
                        "has-changes": False,
                    },
                },
                {"id": "run-1", "type": "runs", "attributes": {"status": "applied"}},
            ]
        },
        {"page[size]": "20", "filter[operation]": OPERATIONS},
    )

    assert _call("run_list", {"organization": "o", "workspace": "listed"}) == _success(
        runs=[
            {
                "id": "run-2",
                "status": "planned",
                "created_at": "2026-11-02T09:00:00.000Z",
                "source": "tfe-api",
                "message": "Triggered via API",
                "plan_only": True,
                "has_changes": False,
            },
            {
                "id": "run-1",
                "status": "applied",
                "created_at": None,
                "source": None,
                "message": None,
                "plan_only": None,
                "has_changes": None,
            },
        ]
    )
    assert fake.requests == [
        "/organizations/o/workspaces/listed",
        "/workspaces/ws-listed/runs",
    ]


def test_run_list_asks_for_limit_runs(fake: FakeApi) -> None:
    """The limit input is the page size of the run list request."""
    fake.answer("/organizations/o/workspaces/listed", _workspace())
    fake.answer(
        "/workspaces/ws-listed/runs",
        {"data": []},
        {"page[size]": "5", "filter[operation]": OPERATIONS},
    )

    assert _call(
        "run_list", {"organization": "o", "workspace": "listed", "limit": 5}
    ) == _success(runs=[])


def test_run_list_refuses_an_unlisted_workspace_before_any_request(
    fake: FakeApi,
) -> None:
    """A workspace the list does not name is refused, and nothing is read."""
    assert _call("run_list", {"organization": "o", "workspace": "other"}) == (
        _refusal(REFUSED_OTHER)
    )
    assert fake.requests == []


def test_run_list_fails_on_a_workspace_id_unsafe_in_a_path(fake: FakeApi) -> None:
    """A workspace ID that is not an HCP Terraform ID fails before the run read."""
    fake.answer("/organizations/o/workspaces/listed", _workspace("../x"))

    assert _call("run_list", {"organization": "o", "workspace": "listed"}) == (
        _failure("'../x' is not an HCP Terraform ID\n")
    )
    assert fake.requests == ["/organizations/o/workspaces/listed"]


def test_run_view_returns_the_run_with_its_commit_plan_and_apply(
    fake: FakeApi,
) -> None:
    """The run, its plan, its apply, and its commit are read in that order."""
    _serve_listed_run(fake)

    assert _call("run_view", {"run_id": "run-1"}) == _success(
        run={
            "id": "run-1",
            "status": "applied",
            "status_timestamps": TIMESTAMPS,
            "workspace": "o/listed",
            "commit": {
                "sha": "abc123",
                "branch": "main",
                "url": "https://github.com/o/r/commit/abc123",
            },
            "plan": {
                "id": "plan-1",
                "status": "finished",
                "resource_additions": 1,
                "resource_changes": 2,
                "resource_destructions": 0,
            },
            "apply": {"id": "apply-1", "status": "finished"},
        }
    )
    assert fake.requests == [
        "/runs/run-1",
        "/workspaces/ws-listed",
        "/plans/plan-1",
        "/applies/apply-1",
        INGRESS_PATH,
    ]


def test_run_view_returns_null_for_what_a_run_does_not_have(fake: FakeApi) -> None:
    """A run with no plan, apply, or configuration version reads nothing more."""
    fake.answer("/runs/run-1", _run(plan_id=None, apply_id=None, version_id=None))
    fake.answer("/workspaces/ws-listed", _workspace())

    assert _call("run_view", {"run_id": "run-1"}) == _success(
        run={
            "id": "run-1",
            "status": "applied",
            "status_timestamps": TIMESTAMPS,
            "workspace": "o/listed",
            "commit": None,
            "plan": None,
            "apply": None,
        }
    )
    assert fake.requests == ["/runs/run-1", "/workspaces/ws-listed"]


def test_run_view_reads_a_404_for_ingress_attributes_as_no_commit(
    fake: FakeApi,
) -> None:
    """A configuration version with no ingress attributes means no commit."""
    _serve_listed_run(fake)
    fake.answer(
        INGRESS_PATH, ApiError(f"GET {INGRESS_PATH} answered 404: no", status=404)
    )

    result = _call("run_view", {"run_id": "run-1"})

    assert (result["exit_code"], result["run"]["commit"]) == (0, None)


def test_run_view_fails_on_any_other_ingress_attributes_failure(
    fake: FakeApi,
) -> None:
    """An ingress attributes failure other than 404 fails the action."""
    _serve_listed_run(fake)
    fake.answer(
        INGRESS_PATH, ApiError(f"GET {INGRESS_PATH} answered 500: boom", status=500)
    )

    assert _call("run_view", {"run_id": "run-1"}) == _failure(
        f"GET {INGRESS_PATH} answered 500: boom\n"
    )


def test_run_view_fails_on_a_run_id_unsafe_in_a_path(fake: FakeApi) -> None:
    """A run ID that is not an HCP Terraform ID fails before any request."""
    assert _call("run_view", {"run_id": "run-1/../x"}) == _failure(
        "'run-1/../x' is not an HCP Terraform ID\n"
    )
    assert fake.requests == []


@pytest.mark.parametrize("name", RUN_ACTIONS)
def test_a_run_in_an_unlisted_workspace_is_refused_after_two_reads(
    fake: FakeApi, name: str
) -> None:
    """Only the run and its workspace are read before the workspace is refused."""
    fake.answer("/runs/run-2", _run("run-2", "ws-other"))
    fake.answer("/workspaces/ws-other", _workspace("ws-other", "other"))

    assert _call(name, {"run_id": "run-2"}) == _refusal(REFUSED_OTHER)
    assert fake.requests == ["/runs/run-2", "/workspaces/ws-other"]


@pytest.mark.parametrize("name", RUN_ACTIONS)
def test_a_run_whose_workspace_names_no_organization_fails(
    fake: FakeApi, name: str
) -> None:
    """A workspace answer without an organization and a name fails."""
    fake.answer("/runs/run-1", _run())
    fake.answer(
        "/workspaces/ws-listed",
        {"data": {"id": "ws-listed", "type": "workspaces", "attributes": {}}},
    )

    assert _call(name, {"run_id": "run-1"}) == _failure(
        "workspace 'ws-listed' answered no organization and name\n"
    )


@pytest.mark.parametrize("name", RUN_ACTIONS)
def test_a_run_whose_workspace_id_is_unsafe_fails_before_reading_it(
    fake: FakeApi, name: str
) -> None:
    """A run's workspace ID that is not an HCP Terraform ID is never requested."""
    fake.answer("/runs/run-1", _run(workspace_id="ws-1/../x"))

    assert _call(name, {"run_id": "run-1"}) == _failure(
        "'ws-1/../x' is not an HCP Terraform ID\n"
    )
    assert fake.requests == ["/runs/run-1"]


@pytest.mark.parametrize(
    ("name", "path", "url"),
    [
        ("plan_log", "/plans/plan-1", PLAN_LOG_URL),
        ("apply_log", "/applies/apply-1", APPLY_LOG_URL),
    ],
)
def test_a_log_action_returns_the_log_text(
    fake: FakeApi, name: str, path: str, url: str
) -> None:
    """The log comes from the plan's or apply's log-read-url."""
    _serve_listed_run(fake)
    fake.logs[url] = LOG_TEXT

    assert _call(name, {"run_id": "run-1"}) == _success(log=LOG_TEXT)
    assert fake.requests == ["/runs/run-1", "/workspaces/ws-listed", path, url]


@pytest.mark.parametrize(
    ("name", "noun"), [("plan_log", "plan"), ("apply_log", "apply")]
)
def test_a_log_action_fails_on_a_run_with_no_such_relationship(
    fake: FakeApi, name: str, noun: str
) -> None:
    """A run with no plan or apply has no log yet."""
    fake.answer("/runs/run-1", _run(plan_id=None, apply_id=None))
    fake.answer("/workspaces/ws-listed", _workspace())

    assert _call(name, {"run_id": "run-1"}) == _failure(
        f"run 'run-1' has no {noun} log yet\n"
    )
    assert fake.requests == ["/runs/run-1", "/workspaces/ws-listed"]


@pytest.mark.parametrize(
    ("name", "noun", "path"),
    [("plan_log", "plan", "/plans/plan-1"), ("apply_log", "apply", "/applies/apply-1")],
)
def test_a_log_action_fails_on_a_plan_or_apply_with_no_log_url(
    fake: FakeApi, name: str, noun: str, path: str
) -> None:
    """A plan or apply without a log-read-url has no log yet."""
    fake.answer("/runs/run-1", _run())
    fake.answer("/workspaces/ws-listed", _workspace())
    fake.answer(path, {"data": {"id": "x-1", "attributes": {"status": "pending"}}})

    assert _call(name, {"run_id": "run-1"}) == _failure(
        f"run 'run-1' has no {noun} log yet\n"
    )


def test_a_log_url_refusal_becomes_a_refusal_result(fake: FakeApi) -> None:
    """get_log's refusal of a log-read-url is exit code 2 with the prefix."""
    _serve_listed_run(fake)
    fake.logs[PLAN_LOG_URL] = RefusalError("log-read-url is off the log host")

    assert _call("plan_log", {"run_id": "run-1"}) == _refusal(
        "hcp-terraform plugin refused: log-read-url is off the log host\n"
    )


def _change(address: object, actions: object) -> dict[str, object]:
    return {
        "address": address,
        "mode": "managed",
        "change": {"actions": actions, "before": None, "after": {}},
    }


def _plan_json(*changes: object) -> bytes:
    return json.dumps(
        {"format_version": "1.2", "resource_changes": list(changes)}
    ).encode()


def _serve_plan_json(fake: FakeApi, body: bytes | ApiError | RefusalError) -> None:
    _serve_listed_run(fake)
    fake.redirects[JSON_OUTPUT_PATH] = DOWNLOAD_URL
    fake.downloads[DOWNLOAD_URL] = body


def _summary(**members: object) -> dict[str, object]:
    return _success(summary={**PLAN_COUNTS, **members})


def _unavailable(reason: str) -> dict[str, object]:
    return _summary(resources=None, resources_unavailable=reason)


def test_plan_summary_returns_the_changing_resources_in_plan_order(
    fake: FakeApi,
) -> None:
    """The counts come from the plan, and every entry but a no-op from its JSON."""
    _serve_plan_json(
        fake,
        _plan_json(
            _change("aws_s3_bucket.logs", ["create"]),
            _change("aws_iam_role.unchanged", ["no-op"]),
            _change("azurerm_key_vault.main", ["delete", "create"]),
            _change("aws_iam_role.reader", ["update"]),
            _change("aws_instance.old", ["no-op", "delete"]),
        ),
    )

    assert _call("plan_summary", {"run_id": "run-1"}) == _summary(
        resources=[
            {"address": "aws_s3_bucket.logs", "actions": ["create"]},
            {"address": "azurerm_key_vault.main", "actions": ["delete", "create"]},
            {"address": "aws_iam_role.reader", "actions": ["update"]},
            {"address": "aws_instance.old", "actions": ["no-op", "delete"]},
        ],
        resources_unavailable=None,
    )
    assert fake.requests == [
        "/runs/run-1",
        "/workspaces/ws-listed",
        "/plans/plan-1",
        JSON_OUTPUT_PATH,
        DOWNLOAD_URL,
    ]


def test_plan_summary_gives_null_for_what_the_plan_does_not_say(
    fake: FakeApi,
) -> None:
    """A count or status the plan answer lacks is null."""
    _serve_plan_json(fake, _plan_json())
    fake.answer("/plans/plan-1", {"data": {"id": "plan-1", "type": "plans"}})

    assert _call("plan_summary", {"run_id": "run-1"}) == _summary(
        plan_status=None,
        resource_additions=None,
        resource_changes=None,
        resource_destructions=None,
        has_changes=None,
        resources=[],
        resources_unavailable=None,
    )


@pytest.mark.parametrize(
    "entry",
    [
        _change(7, ["create"]),
        _change(None, ["create"]),
        _change("a.b", "create"),
        _change("a.b", [1]),
        _change("a.b", None),
        {"address": "a.b"},
        {"address": "a.b", "change": ["create"]},
        "a.b",
    ],
)
def test_plan_summary_skips_an_entry_it_cannot_read(
    fake: FakeApi, entry: object
) -> None:
    """An entry with no string address or no list of string actions is dropped."""
    _serve_plan_json(fake, _plan_json(entry, _change("c.d", ["create"])))

    assert _call("plan_summary", {"run_id": "run-1"}) == _summary(
        resources=[{"address": "c.d", "actions": ["create"]}],
        resources_unavailable=None,
    )


def test_plan_summary_cuts_more_than_500_resources_to_500(fake: FakeApi) -> None:
    """501 changing resources give the first 500 and truncated."""
    changes = [_change(f"r.n{index}", ["create"]) for index in range(501)]
    _serve_plan_json(fake, _plan_json(*changes))

    result = _call("plan_summary", {"run_id": "run-1"})

    assert result["summary"]["truncated"] is True
    assert result["summary"]["resources"] == [
        {"address": f"r.n{index}", "actions": ["create"]} for index in range(500)
    ]


def test_plan_summary_keeps_500_resources_untruncated(fake: FakeApi) -> None:
    """500 changing resources beside a no-op are whole, with no truncated member."""
    changes = [_change(f"r.n{index}", ["create"]) for index in range(500)]
    _serve_plan_json(fake, _plan_json(_change("r.same", ["no-op"]), *changes))

    result = _call("plan_summary", {"run_id": "run-1"})

    assert "truncated" not in result["summary"]
    assert len(result["summary"]["resources"]) == 500


@pytest.mark.parametrize(
    ("redirect", "download", "reason"),
    [
        (
            ApiError(f"GET {JSON_OUTPUT_PATH} answered 204, not a redirect", 204),
            None,
            "the plan JSON is not ready: the plan has not finished",
        ),
        (
            ApiError(f"GET {JSON_OUTPUT_PATH} answered 403: forbidden", 403),
            None,
            f"GET {JSON_OUTPUT_PATH} answered 403: forbidden",
        ),
        (
            DOWNLOAD_URL,
            ApiError("the plan JSON download answered 404", status=404),
            "the plan JSON download answered 404",
        ),
        (
            DOWNLOAD_URL,
            ApiError("the plan JSON download failed: TimeoutError"),
            "the plan JSON download failed: TimeoutError",
        ),
    ],
)
def test_plan_summary_keeps_the_counts_when_the_plan_json_cannot_be_read(
    fake: FakeApi, redirect: str | ApiError, download: ApiError | None, reason: str
) -> None:
    """A failed redirect or download gives null resources and the reason."""
    _serve_listed_run(fake)
    fake.redirects[JSON_OUTPUT_PATH] = redirect
    if download is not None:
        fake.downloads[DOWNLOAD_URL] = download

    assert _call("plan_summary", {"run_id": "run-1"}) == _unavailable(reason)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"[]", "the plan JSON is not a JSON object"),
        (b'"resource_changes"', "the plan JSON is not a JSON object"),
        (b"{not json", "the plan JSON is not a JSON object"),
        (b"\xff\xfe", "the plan JSON is not a JSON object"),
        (
            b'{"resource_changes": {"a.b": ["create"]}}',
            "the plan JSON's resource_changes is not a list",
        ),
    ],
)
def test_plan_summary_gives_null_resources_for_a_plan_json_it_cannot_read(
    fake: FakeApi, body: bytes, reason: str
) -> None:
    """A body that is not an object holding a resource_changes list gives null."""
    _serve_plan_json(fake, body)

    assert _call("plan_summary", {"run_id": "run-1"}) == _unavailable(reason)


def test_plan_summary_reads_an_absent_resource_changes_as_no_change(
    fake: FakeApi,
) -> None:
    """A plan JSON with no resource_changes member is an empty list."""
    _serve_plan_json(fake, b'{"format_version": "1.2"}')

    assert _call("plan_summary", {"run_id": "run-1"}) == _summary(
        resources=[], resources_unavailable=None
    )


def test_plan_summary_refuses_a_download_url_off_the_download_host(
    fake: FakeApi,
) -> None:
    """get_download's refusal of the Location is exit code 2 with the prefix."""
    _serve_plan_json(
        fake, RefusalError("the plan JSON download URL is https://evil.example")
    )

    assert _call("plan_summary", {"run_id": "run-1"}) == _refusal(
        "hcp-terraform plugin refused: the plan JSON download URL is "
        "https://evil.example\n"
    )


def test_plan_summary_fails_on_a_run_with_no_plan(fake: FakeApi) -> None:
    """A run with no plan yet is exit code 1, and nothing past the run is read."""
    fake.answer("/runs/run-1", _run(plan_id=None))
    fake.answer("/workspaces/ws-listed", _workspace())

    assert _call("plan_summary", {"run_id": "run-1"}) == _failure(
        "run 'run-1' has no plan yet\n"
    )
    assert fake.requests == ["/runs/run-1", "/workspaces/ws-listed"]


def test_plan_summary_returns_no_value_from_the_plan_json(fake: FakeApi) -> None:
    """Values in before, after, variables, and prior_state never reach the result."""
    entry = {
        "address": "aws_db_instance.main",
        "change": {
            "actions": ["update"],
            "before": {"password": PLAN_SECRET},
            "after": {"password": PLAN_SECRET},
            "after_unknown": {},
        },
    }
    body = json.dumps(
        {
            "variables": {"db_password": {"value": PLAN_SECRET}},
            "prior_state": {"values": {"password": PLAN_SECRET}},
            "resource_changes": [entry],
        }
    ).encode()
    _serve_plan_json(fake, body)

    result = _call("plan_summary", {"run_id": "run-1"})

    assert result["summary"]["resources"] == [
        {"address": "aws_db_instance.main", "actions": ["update"]}
    ]
    assert PLAN_SECRET not in json.dumps(result)


class FakeClock:
    """Stands in for the actions module's clock: time passes in sleep, and per read."""

    def __init__(self) -> None:
        """Start at zero seconds, with no sleeps and no time passing per read."""
        self.now = 0.0
        self.read_seconds = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        """Return the seconds passed, then pass read_seconds."""
        seconds = self.now
        self.now += self.read_seconds
        return seconds

    def sleep(self, seconds: float) -> None:
        """Record seconds, then pass them; refuse a negative wait as time.sleep does.

        Raises:
            ValueError: seconds is negative.
        """
        if seconds < 0:
            raise ValueError(f"sleep length must be non-negative, got {seconds!r}")
        self.sleeps.append(seconds)
        self.now += seconds

    def time(self) -> float:
        """Return the wall clock, WALL_START plus the seconds passed."""
        return WALL_START + self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Put a FakeClock in place of the actions module's clock and sleep."""
    fake_clock = FakeClock()
    monkeypatch.setattr(actions, "monotonic", fake_clock.monotonic)
    monkeypatch.setattr(actions, "sleep", fake_clock.sleep)
    monkeypatch.setattr(actions, "time", fake_clock.time)
    return fake_clock


def _serve_run_polls(fake: FakeApi, *polls: str | dict[str, object] | ApiError) -> None:
    """Answer each read of run-1 by the next poll: a status, a body, or an error."""
    fake.answer("/workspaces/ws-listed", _workspace())
    fake.queue(
        "/runs/run-1",
        *(_run(status=poll) if isinstance(poll, str) else poll for poll in polls),
    )


def _seen(status: str, clock_time: str) -> dict[str, object]:
    return {"status": status, "seen_at": f"2026-12-18T{clock_time}Z"}


def _waited(
    status: str, changes: list[dict[str, object]], succeeded: bool | None = None
) -> dict[str, object]:
    return _success(
        run={
            "id": "run-1",
            "status": status,
            "final": succeeded is not None,
            "succeeded": succeeded,
            "changes": changes,
        }
    )


@pytest.mark.parametrize(
    ("status", "succeeded"),
    [
        ("applied", True),
        ("planned_and_finished", True),
        ("planned_and_saved", True),
        ("errored", False),
        ("discarded", False),
        ("canceled", False),
        ("force_canceled", False),
        ("policy_soft_failed", False),
    ],
)
def test_run_wait_ends_at_the_first_poll_on_a_final_status(
    fake: FakeApi, clock: FakeClock, status: str, succeeded: bool
) -> None:
    """A final status at the first poll returns at once, with whether it succeeded."""
    _serve_run_polls(fake, status)

    assert _call("run_wait", {"run_id": "run-1"}) == _waited(
        status, [_seen(status, "10:00:00")], succeeded
    )
    assert clock.sleeps == []
    assert fake.requests == ["/runs/run-1", "/workspaces/ws-listed"]


def test_run_wait_records_each_status_change_until_a_final_status(
    fake: FakeApi, clock: FakeClock
) -> None:
    """Each new status is recorded with its time; a repeated status is not."""
    _serve_run_polls(fake, "plan_queued", "planning", "planning", "applying", "applied")

    assert _call("run_wait", {"run_id": "run-1"}) == _waited(
        "applied",
        [
            _seen("plan_queued", "10:00:00"),
            _seen("planning", "10:00:15"),
            _seen("applying", "10:00:45"),
            _seen("applied", "10:01:00"),
        ],
        succeeded=True,
    )
    assert clock.sleeps == [15, 15, 15, 15]
    assert (
        fake.requests == ["/runs/run-1", "/workspaces/ws-listed"] + ["/runs/run-1"] * 4
    )


def test_run_wait_that_runs_out_polls_once_at_the_deadline(
    fake: FakeApi, clock: FakeClock
) -> None:
    """The last sleep ends at the deadline, one poll follows, and nothing is final."""
    _serve_run_polls(fake, "planning", "planning", "planning", "planning", "applied")

    assert _call("run_wait", {"run_id": "run-1", "wait_seconds": 40}) == _waited(
        "planning", [_seen("planning", "10:00:00")]
    )
    assert clock.sleeps == [15, 15, 10]
    assert fake.queues["/runs/run-1"] == [_run(status="applied")]


def test_run_wait_sleeps_no_negative_time_when_the_deadline_passes_mid_check(
    fake: FakeApi, clock: FakeClock
) -> None:
    """A deadline passed between the check and the sleep ends the wait cleanly."""
    clock.read_seconds = 0.6
    _serve_run_polls(fake, "planning", "planning", "applied")

    assert _call("run_wait", {"run_id": "run-1", "wait_seconds": 1}) == _waited(
        "planning", [_seen("planning", "10:00:00")]
    )
    assert clock.sleeps == [pytest.approx(0.4)]


def test_run_wait_waits_300_seconds_by_default(fake: FakeApi, clock: FakeClock) -> None:
    """With no wait_seconds, the wait runs out after 300 seconds."""
    _serve_run_polls(fake, *["planning"] * 21)

    result = _call("run_wait", {"run_id": "run-1"})

    assert result == _waited("planning", [_seen("planning", "10:00:00")])
    assert clock.sleeps == [15] * 20


def test_run_wait_goes_on_through_four_failures_in_a_row(
    fake: FakeApi, clock: FakeClock
) -> None:
    """A successful poll resets the count, so two runs of four failures pass."""
    _serve_run_polls(
        fake, "planning", *[BLIP] * 4, "applying", *[BLIP] * 4, "applying", "applied"
    )

    assert _call("run_wait", {"run_id": "run-1"}) == _waited(
        "applied",
        [
            _seen("planning", "10:00:00"),
            _seen("applying", "10:01:15"),
            _seen("applied", "10:02:45"),
        ],
        succeeded=True,
    )


def test_run_wait_fails_on_the_fifth_failure_in_a_row(
    fake: FakeApi, clock: FakeClock
) -> None:
    """Five failed polls in a row are exit code 1, naming the count and the last."""
    last = ApiError("GET /runs/run-1 answered 503: unavailable", status=503)
    _serve_run_polls(fake, "planning", *[BLIP] * 4, last, "applied")

    assert _call("run_wait", {"run_id": "run-1"}) == _failure(
        "5 polls of run 'run-1' failed in a row; the last: "
        "GET /runs/run-1 answered 503: unavailable\n"
    )
    assert clock.sleeps == [15] * 5


def test_run_wait_counts_a_poll_with_no_status_as_a_failure(
    fake: FakeApi, clock: FakeClock
) -> None:
    """A later answer with no status is a failed poll, and keeps the last status."""
    _serve_run_polls(fake, "planning", *[_run(status=None)] * 5)

    assert _call("run_wait", {"run_id": "run-1"}) == _failure(
        "5 polls of run 'run-1' failed in a row; the last: "
        "GET /runs/run-1 answered no status\n"
    )


def test_run_wait_returns_the_last_status_when_failures_outlast_the_deadline(
    fake: FakeApi, clock: FakeClock
) -> None:
    """Fewer than five failures up to the deadline are exit code 0, not final."""
    _serve_run_polls(fake, "applying", *[BLIP] * 3, "applied")

    assert _call("run_wait", {"run_id": "run-1", "wait_seconds": 45}) == _waited(
        "applying", [_seen("applying", "10:00:00")]
    )
    assert clock.sleeps == [15, 15, 15]


def test_run_wait_fails_on_a_failed_first_poll(fake: FakeApi, clock: FakeClock) -> None:
    """A first read that fails is exit code 1, with no sleep and no retry."""
    fake.answer("/workspaces/ws-listed", _workspace())

    assert _call("run_wait", {"run_id": "run-1"}) == _failure(
        "GET /runs/run-1 answered 404: no\n"
    )
    assert clock.sleeps == []
    assert fake.requests == ["/runs/run-1"]


def test_run_wait_fails_on_a_first_poll_with_no_status(
    fake: FakeApi, clock: FakeClock
) -> None:
    """A first answer with no status is exit code 1, with no sleep."""
    _serve_run_polls(fake, _run(status=None))

    assert _call("run_wait", {"run_id": "run-1"}) == _failure(
        "GET /runs/run-1 answered no status\n"
    )
    assert clock.sleeps == []


def test_run_wait_refuses_an_unlisted_workspace_with_no_sleep(
    fake: FakeApi, clock: FakeClock
) -> None:
    """A run in an unlisted workspace is refused after two reads, before any wait."""
    fake.answer("/runs/run-2", _run("run-2", "ws-other"))
    fake.answer("/workspaces/ws-other", _workspace("ws-other", "other"))

    assert _call("run_wait", {"run_id": "run-2"}) == _refusal(REFUSED_OTHER)
    assert fake.requests == ["/runs/run-2", "/workspaces/ws-other"]
    assert clock.sleeps == []

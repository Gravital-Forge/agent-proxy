import re
import stat
from pathlib import Path

import pytest
from agent_proxy.runner import Outcome
from harness import GRANT_ENV, NEON_API_KEY, FakeApiLog, RunAction

API_HOST = "console.neon.tech"
PROJECT_PATH = f"/api/v2/projects/{GRANT_ENV['NEON_PROJECT_ID']}"
BRANCHES_PATH = f"{PROJECT_PATH}/branches"
CONNECTION_URI_PATH = f"{PROJECT_PATH}/connection_uri"
OPERATIONS_PATH = f"{PROJECT_PATH}/operations/"
PARENT_BRANCH_NAME = "main"
BRANCH_NAME = re.compile(r"run-[0-9]{8}t[0-9]{6}z-[0-9a-f]{6}")
OUTSIDE_PREFIX = "other-20261130t101500z-a1b2c3"
ENV_FILE_MODE = 0o640


def succeeded(**data: object) -> dict[str, object]:
    """Return a successful result holding data."""
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def fake_uri(branch_id: str) -> str:
    """Return the URI the fake answers for branch_id after one password reset."""
    return (
        f"postgresql://{GRANT_ENV['NEON_ROLE_NAME']}:{branch_id}-password-1"
        f"@ep-{branch_id}.fake-neon.test/{GRANT_ENV['NEON_DATABASE_NAME']}"
        "?sslmode=require"
    )


def branches_on_the_fake(log: list[dict[str, object]]) -> list[str]:
    """Return the branch names the fake held after the last request it logged."""
    return [branch["name"] for branch in log[-1]["branches"]]


def env_files(root: Path) -> list[Path]:
    """Return the .env files in root."""
    return sorted(root.glob("*.env"))


@pytest.fixture
def created(run_action: RunAction) -> dict[str, str]:
    """The branch a successful branch_create returned."""
    outcome = run_action("branch_create", {})
    assert outcome.content["exit_code"] == 0, outcome.content
    branch = outcome.content["branch"]
    assert isinstance(branch, dict)
    return branch


@pytest.fixture
def deleted(run_action: RunAction, created: dict[str, str]) -> Outcome:
    """The outcome of branch_delete of the created branch."""
    return run_action("branch_delete", {"name": created["name"]})


def test_branch_create_returns_the_new_branch(
    run_action: RunAction, fake_api_log: FakeApiLog, root: Path
) -> None:
    """A create returns the branch the fake made, with the expiry it was sent."""
    outcome = run_action("branch_create", {})

    create = fake_api_log()[0]
    sent = create["body"]["branch"]
    (made,) = [
        branch for branch in create["branches"] if branch["name"] != PARENT_BRANCH_NAME
    ]
    assert create["path"] == BRANCHES_PATH
    assert BRANCH_NAME.fullmatch(made["name"])
    assert sent["name"] == made["name"]
    assert outcome.content == succeeded(
        branch={
            "name": made["name"],
            "id": made["id"],
            "expires_at": sent["expires_at"],
            "env_file": str(root / f"{made['name']}.env"),
        }
    )


def test_branch_create_writes_the_fakes_uri_to_the_env_file(
    created: dict[str, str], root: Path
) -> None:
    """The env file holds the URI the fake answered, single-quoted, and nothing else."""
    env_file = Path(created["env_file"])

    assert env_files(root) == [env_file]
    assert env_file.read_text() == f"DATABASE_URL='{fake_uri(created['id'])}'\n"


def test_branch_create_makes_the_env_file_mode_0640(created: dict[str, str]) -> None:
    """The env file's mode gives the owner read and write, the group read only."""
    assert stat.S_IMODE(Path(created["env_file"]).stat().st_mode) == ENV_FILE_MODE


def test_branch_create_waits_for_a_running_operation_before_the_reset(
    created: dict[str, str], fake_api_log: FakeApiLog
) -> None:
    """The plugin polls an operation the fake answers running, then resets."""
    log = fake_api_log()
    paths = [request["path"] for request in log]
    statuses = [request["operation_status"] for request in log]
    reset = next(
        index for index, path in enumerate(paths) if path.endswith("/reset_password")
    )

    assert "running" in statuses[:reset]
    assert statuses[reset - 1] == "finished"


def test_branch_delete_deletes_the_branch_and_its_env_file(
    deleted: Outcome,
    created: dict[str, str],
    fake_api_log: FakeApiLog,
    root: Path,
) -> None:
    """A delete of the created name removes the branch on the fake and its file."""
    assert deleted.content == succeeded(name=created["name"], deleted=True)
    assert branches_on_the_fake(fake_api_log()) == [PARENT_BRANCH_NAME]
    assert env_files(root) == []


def test_a_second_branch_delete_deletes_nothing(
    run_action: RunAction, deleted: Outcome, created: dict[str, str]
) -> None:
    """A delete of a name already deleted answers deleted false."""
    outcome = run_action("branch_delete", {"name": created["name"]})

    assert outcome.content == succeeded(name=created["name"], deleted=False)


def test_branch_delete_refuses_a_name_outside_the_prefix_before_any_request(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A name not under the grant's prefix is refused, and nothing reaches the fake."""
    outcome = run_action("branch_delete", {"name": OUTSIDE_PREFIX})

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            f"neon plugin refused: '{OUTSIDE_PREFIX}' is not a branch name "
            "under prefix 'run'\n"
        ),
    }
    assert fake_api_log() == []


def test_a_create_whose_uri_read_fails_leaves_no_branch_and_no_file(
    run_action: RunAction, fake_api_log: FakeApiLog, root: Path
) -> None:
    """A failed connection URI read deletes the new branch and writes no file."""
    outcome = run_action(
        "branch_create", {}, env={**GRANT_ENV, "NEON_ROLE_NAME": "fail_uri"}
    )

    log = fake_api_log()
    name = log[0]["body"]["branch"]["name"]
    assert outcome.content == {
        "exit_code": 1,
        "stdout": "",
        "stderr": (
            f"GET {CONNECTION_URI_PATH.removeprefix('/api/v2')} answered 500: "
            '{"code": "FAKE_FAILURE", "message": "the fake fails this role\'s URI"}'
            f"; the branch {name} was deleted\n"
        ),
    }
    assert branches_on_the_fake(log) == [PARENT_BRANCH_NAME]
    assert env_files(root) == []


def test_every_request_goes_to_the_api_host_with_the_key(
    run_action: RunAction, deleted: Outcome, fake_api_log: FakeApiLog
) -> None:
    """Each request of a create and a delete reaches the API host, carrying the key."""
    run_action("branch_delete", {"name": OUTSIDE_PREFIX})
    log = fake_api_log()

    assert {(request["host"], request["authorization"]) for request in log} == {
        (API_HOST, f"Bearer {NEON_API_KEY}")
    }
    assert all(request["path"].startswith(PROJECT_PATH) for request in log)

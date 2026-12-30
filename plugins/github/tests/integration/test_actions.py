import json
from pathlib import Path

import pytest
from agent_proxy.config import Root
from agent_proxy.egress import CageNetwork
from harness import GITHUB_TOKEN, RunAction

CHECKS_7 = (
    "build\tfail\t1m\thttps://github.com/o/n/actions/runs/101/job/1\t\n"
    "lint\tpass\t10s\thttps://github.com/o/n/actions/runs/102/job/2\t\n"
    "test\tfail\t2m\thttps://github.com/o/n/actions/runs/101/job/3\t\n"
)
LISTED = {"GITHUB_REPOS": "o/n"}
UNLISTED_STDERR = "github plugin refused: repository 'o/n' is not in GITHUB_REPOS\n"
NO_REPOS_STDERR = (
    "github plugin refused: "
    "GITHUB_REPOS is not set or names no repository; the grant's env sets it\n"
)
ATTACH_OFF_STDERR = (
    "github plugin refused: attach is off: GITHUB_PR_ATTACHMENTS is 'off'\n"
)


def echoed(*argv: str) -> dict[str, object]:
    """Return the result of a gh call the stub answers by echoing its argv."""
    echo = {"argv": list(argv), "gh_token": GITHUB_TOKEN}
    return {
        "exit_code": 0,
        "stdout": json.dumps(echo, separators=(",", ":")) + "\n",
        "stderr": "",
    }


@pytest.fixture
def stub_log(tmp_path: Path) -> Path:
    """The file the stub gh logs each argv to, in a directory a root can grant."""
    log_dir = tmp_path / "gh-log"
    log_dir.mkdir()
    return log_dir / "gh.log"


def test_pr_create_passes_every_field_to_gh(run_action: RunAction) -> None:
    """The pr_create action calls gh pr create with each field as one flag."""
    arguments = {
        "repo": "o/n",
        "base": "main",
        "head": "task/x",
        "title": "t",
        "body": "b",
    }

    outcome = run_action("pr_create", arguments, env=LISTED)

    assert outcome.content == echoed(
        "pr",
        "create",
        "--repo",
        "o/n",
        "--base=main",
        "--head=task/x",
        "--title=t",
        "--body=b",
    )


def test_pr_edit_passes_the_given_field(run_action: RunAction) -> None:
    """The pr_edit action calls gh pr edit with only the title it was given."""
    arguments = {"repo": "o/n", "pr_number": 3, "title": "t"}

    outcome = run_action("pr_edit", arguments, env=LISTED)

    assert outcome.content == echoed("pr", "edit", "3", "--repo", "o/n", "--title=t")


def test_pr_view_asks_for_the_default_fields(run_action: RunAction) -> None:
    """The pr_view action with no fields asks gh for the default JSON fields."""
    outcome = run_action("pr_view", {"repo": "o/n", "pr": "3"}, env=LISTED)

    assert outcome.content == echoed(
        "pr",
        "view",
        "3",
        "--repo",
        "o/n",
        "--json=number,title,url,headRefName,state,statusCheckRollup",
    )


def test_pr_list_passes_repo_and_head(run_action: RunAction) -> None:
    """The pr_list action forms gh pr list with its JSON fields, repo, and head."""
    outcome = run_action("pr_list", {"repo": "o/n", "head": "task/x"}, env=LISTED)

    assert outcome.content == echoed(
        "pr",
        "list",
        "--json",
        "number,title,url,headRefName,state",
        "--repo",
        "o/n",
        "--head",
        "task/x",
    )


def test_pr_fetch_joins_the_three_comment_lists(run_action: RunAction) -> None:
    """The pr_fetch action on 5 returns the three lists the stub gives."""
    outcome = run_action("pr_fetch", {"repo": "o/n", "pr_number": 5}, env=LISTED)

    assert outcome.content == {
        "exit_code": 0,
        "stdout": (
            '{"inline_comments":[{"id":1}],"reviews":[{"id":2}],'
            '"conversation":[{"id":3}]}'
        ),
        "stderr": "",
    }


def test_pr_fetch_returns_the_first_failing_call(run_action: RunAction) -> None:
    """The pr_fetch action on 6 returns the failed reviews call's result."""
    outcome = run_action("pr_fetch", {"repo": "o/n", "pr_number": 6}, env=LISTED)

    assert outcome.content == {
        "exit_code": 1,
        "stdout": "",
        "stderr": "HTTP 404: Not Found\n",
    }


def test_pr_reply_posts_a_reply_to_a_comment(run_action: RunAction) -> None:
    """The pr_reply action with comment_id posts to that comment's replies."""
    arguments = {"repo": "o/n", "pr_number": 3, "body": "hi", "comment_id": 4}

    outcome = run_action("pr_reply", arguments, env=LISTED)

    assert outcome.content == echoed(
        "api",
        "-X",
        "POST",
        "repos/o/n/pulls/3/comments/4/replies",
        "-f",
        "body=hi",
    )


def test_tag_list_matches_the_refs_under_the_prefix(run_action: RunAction) -> None:
    """The tag_list action calls gh api --paginate on the prefix's matching refs."""
    outcome = run_action("tag_list", {"repo": "o/n", "prefix": "v"}, env=LISTED)

    assert outcome.content == echoed(
        "api",
        "--paginate",
        "--jq",
        '.[].ref | ltrimstr("refs/tags/")',
        "repos/o/n/git/matching-refs/tags/v",
    )


def test_tag_create_posts_the_ref_and_the_sha(run_action: RunAction) -> None:
    """The tag_create action posts refs/tags/<tag> at the sha to the refs endpoint."""
    sha = "0123456789abcdef0123456789abcdef01234567"

    outcome = run_action(
        "tag_create", {"repo": "o/n", "tag": "v0.6.1", "sha": sha}, env=LISTED
    )

    assert outcome.content == echoed(
        "api",
        "-X",
        "POST",
        "repos/o/n/git/refs",
        "-f",
        "ref=refs/tags/v0.6.1",
        "-f",
        f"sha={sha}",
    )


RERUN_LISTED = {**LISTED, "GITHUB_RERUN_EVENTS": "pull_request"}
READ_OF_RUN = '["api","--jq",".event // \\"\\"","repos/o/n/actions/runs/{run_id}"]'


@pytest.mark.parametrize(
    ("failed_only", "endpoint"), [(False, "rerun"), (True, "rerun-failed-jobs")]
)
def test_run_rerun_posts_to_the_endpoint_failed_only_picks(
    run_action: RunAction, failed_only: bool, endpoint: str
) -> None:
    """The run_rerun action on run 11 posts to rerun, or with failed_only to its jobs.

    The stub echoes the POST's argv.
    """
    arguments = {"repo": "o/n", "run_id": 11, "failed_only": failed_only}

    outcome = run_action("run_rerun", arguments, env=RERUN_LISTED)

    assert outcome.content == echoed(
        "api", "-X", "POST", f"repos/o/n/actions/runs/11/{endpoint}"
    )


def test_run_rerun_refuses_an_unlisted_event_after_the_read_alone(
    run_action: RunAction, stub_log: Path
) -> None:
    """The run_rerun action on run 12, a push, is refused, and gh ran the read only."""
    outcome = run_action(
        "run_rerun",
        {"repo": "o/n", "run_id": 12},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**RERUN_LISTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            "github plugin refused: run 12 was triggered by 'push', "
            "which GITHUB_RERUN_EVENTS does not list\n"
        ),
    }
    assert stub_log.read_text().splitlines() == [READ_OF_RUN.format(run_id=12)]


def test_run_rerun_is_refused_without_an_event_list(
    run_action: RunAction, stub_log: Path
) -> None:
    """The run_rerun action with GITHUB_RERUN_EVENTS unset refuses before gh runs."""
    outcome = run_action(
        "run_rerun",
        {"repo": "o/n", "run_id": 11},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**LISTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            "github plugin refused: GITHUB_RERUN_EVENTS is not set or names no event; "
            "the grant's env sets it\n"
        ),
    }
    assert not stub_log.exists()


MERGE_GRANTED = {
    **LISTED,
    "GITHUB_MERGE_HEAD_PREFIXES": "release/",
    "GITHUB_MERGE_METHOD": "squash",
}
REVIEWED_SHA = "0123456789abcdef0123456789abcdef01234567"
PR_HEAD_JQ = (
    "{state, head_ref: .head.ref, head_sha: .head.sha, "
    "head_repo: .head.repo.full_name, base_repo: .base.repo.full_name}"
)


def logged_read_of_pull_request(number: int) -> str:
    """Return the stub's log line for pr_merge's read of pull request number."""
    argv = ["api", "--jq", PR_HEAD_JQ, f"repos/o/n/pulls/{number}"]
    return json.dumps(argv, separators=(",", ":"))


def test_pr_merge_puts_the_merge_of_a_release_branch_at_head_sha(
    run_action: RunAction,
) -> None:
    """The pr_merge action on 31, open on release/next, sends the merge.

    The stub echoes the PUT's argv.
    """
    arguments = {"repo": "o/n", "pr_number": 31, "head_sha": REVIEWED_SHA}

    outcome = run_action("pr_merge", arguments, env=MERGE_GRANTED)

    assert outcome.content == echoed(
        "api",
        "-X",
        "PUT",
        "repos/o/n/pulls/31/merge",
        "-f",
        f"sha={REVIEWED_SHA}",
        "-f",
        "merge_method=squash",
    )


def test_pr_merge_refuses_a_head_branch_no_prefix_covers_after_the_read_alone(
    run_action: RunAction, stub_log: Path
) -> None:
    """The pr_merge action on 32, open on task/x, is refused after the read alone."""
    outcome = run_action(
        "pr_merge",
        {"repo": "o/n", "pr_number": 32, "head_sha": REVIEWED_SHA},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**MERGE_GRANTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            "github plugin refused: pull request 32 has the head branch 'task/x', "
            "which GITHUB_MERGE_HEAD_PREFIXES does not cover\n"
        ),
    }
    assert stub_log.read_text().splitlines() == [logged_read_of_pull_request(32)]


def test_pr_merge_is_refused_without_a_prefix_list(
    run_action: RunAction, stub_log: Path
) -> None:
    """The pr_merge action without GITHUB_MERGE_HEAD_PREFIXES refuses before gh runs."""
    outcome = run_action(
        "pr_merge",
        {"repo": "o/n", "pr_number": 31, "head_sha": REVIEWED_SHA},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={
            **LISTED,
            "GITHUB_MERGE_METHOD": "squash",
            "GH_STUB_LOG": str(stub_log),
        },
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            "github plugin refused: GITHUB_MERGE_HEAD_PREFIXES is not set or names "
            "no prefix; the grant's env sets it\n"
        ),
    }
    assert not stub_log.exists()


def test_pr_checks_appends_each_failed_jobs_log_url(
    run_action: RunAction, fake_api_network: str, fake_api_ca: Path
) -> None:
    """The pr_checks action on 7 appends the fake's log URLs for jobs 1 and 3."""
    network = CageNetwork(
        name=fake_api_network, environment={"SSL_CERT_FILE": str(fake_api_ca)}
    )

    outcome = run_action(
        "pr_checks",
        {"repo": "o/n", "pr_number": 7},
        roots=[Root(path=str(fake_api_ca.parent), mode="ro")],
        network=network,
        env=LISTED,
    )

    assert outcome.content == {
        "exit_code": 1,
        "stdout": CHECKS_7
        + "Failed job 1 log: https://results-receiver.invalid/job/1?sig=s\n"
        + "Failed job 3 log: https://results-receiver.invalid/job/3?sig=s\n",
        "stderr": "",
    }


def test_pr_checks_returns_a_failed_call_with_no_output(
    run_action: RunAction,
) -> None:
    """The pr_checks action on 8 returns the checks call's result as it is."""
    outcome = run_action("pr_checks", {"repo": "o/n", "pr_number": 8}, env=LISTED)

    assert outcome.content == {
        "exit_code": 1,
        "stdout": "",
        "stderr": "no checks reported\n",
    }


def test_pr_close_passes_comment_and_delete_branch(run_action: RunAction) -> None:
    """The pr_close action adds the comment and the delete-branch flag."""
    arguments = {
        "repo": "o/n",
        "pr_number": 3,
        "comment": "done",
        "delete_branch": True,
    }

    outcome = run_action("pr_close", arguments, env=LISTED)

    assert outcome.content == echoed(
        "pr", "close", "3", "--repo", "o/n", "--comment=done", "--delete-branch"
    )


def test_run_view_passes_the_run_and_log_failed(run_action: RunAction) -> None:
    """The run_view action forms gh run view with the run ID, repo, and flag."""
    arguments = {"repo": "o/n", "run_id": 2, "log_failed": True}

    outcome = run_action("run_view", arguments, env=LISTED)

    assert outcome.content == echoed(
        "run", "view", "2", "--repo", "o/n", "--log-failed"
    )


def test_run_list_passes_the_repo(run_action: RunAction) -> None:
    """The run_list action forms gh run list with the repo."""
    outcome = run_action("run_list", {"repo": "o/n"}, env=LISTED)

    assert outcome.content == echoed("run", "list", "--repo", "o/n")


def test_a_listed_repo_reaches_the_stub_gh_through_gh_cage(
    run_action: RunAction, stub_log: Path
) -> None:
    """The run_list action on a listed repo runs gh, which logs its argv."""
    outcome = run_action(
        "run_list",
        {"repo": "o/n"},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**LISTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == echoed("run", "list", "--repo", "o/n")
    assert stub_log.read_text().splitlines() == ['["run","list","--repo","o/n"]']


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("pr_close", {"repo": "o/n", "pr_number": 3}),
        ("pr_list", {"repo": "o/n"}),
        ("run_view", {"repo": "o/n", "run_id": 2}),
        ("run_list", {"repo": "o/n"}),
    ],
)
def test_an_unlisted_repo_is_refused_before_gh_runs(
    run_action: RunAction, stub_log: Path, name: str, arguments: dict[str, object]
) -> None:
    """A script action and each command action refuse a repo the list omits."""
    outcome = run_action(
        name,
        arguments,
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={"GITHUB_REPOS": "other/*", "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {"exit_code": 2, "stdout": "", "stderr": UNLISTED_STDERR}
    assert not stub_log.exists()


def test_a_command_action_is_refused_without_a_repository_list(
    run_action: RunAction, stub_log: Path
) -> None:
    """The run_list action with GITHUB_REPOS unset refuses before gh runs."""
    outcome = run_action(
        "run_list",
        {"repo": "o/n"},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={"GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {"exit_code": 2, "stdout": "", "stderr": NO_REPOS_STDERR}
    assert not stub_log.exists()


def test_attach_is_refused_when_the_grant_turns_it_off(
    run_action: RunAction, stub_log: Path
) -> None:
    """The pr_edit action with GITHUB_PR_ATTACHMENTS off refuses before gh runs."""
    shot = stub_log.parent / "shot.png"
    shot.write_bytes(b"png")
    arguments = {"repo": "o/n", "pr_number": 3, "attach": [{"path": str(shot)}]}

    outcome = run_action(
        "pr_edit",
        arguments,
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={
            **LISTED,
            "GITHUB_PR_ATTACHMENTS": "off",
            "GH_STUB_LOG": str(stub_log),
        },
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": ATTACH_OFF_STDERR,
    }
    assert not stub_log.exists()


def test_an_attach_path_outside_the_cages_roots_is_refused(
    run_action: RunAction, stub_log: Path, tmp_path: Path
) -> None:
    """The pr_create action refuses a file that no root of the cage holds."""
    outside = tmp_path / "outside"
    outside.mkdir()
    shot = outside / "shot.png"
    shot.write_bytes(b"png")
    arguments = {
        "repo": "o/n",
        "base": "main",
        "head": "task/x",
        "title": "t",
        "body": "b",
        "attach": [{"path": str(shot)}],
    }

    outcome = run_action(
        "pr_create",
        arguments,
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**LISTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            f"github plugin refused: attach path '{shot}' "
            "resolves outside the grant's roots\n"
        ),
    }
    assert not stub_log.exists()


def test_image_upload_returns_the_images_the_stub_took(
    run_action: RunAction, tmp_path: Path
) -> None:
    """The image_upload action on two files of a read-only root returns their links."""
    shots = tmp_path / "shots"
    shots.mkdir()
    paths = [shots / "one.png", shots / "two.jpg"]
    for path in paths:
        path.write_bytes(b"image")

    outcome = run_action(
        "image_upload",
        {"repo": "o/n", "images": [{"path": str(path)} for path in paths]},
        roots=[Root(path=str(shots), mode="ro")],
        env=LISTED,
    )

    assert outcome.content == {
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "images": [
            {
                "path": str(path),
                "url": f"https://github.com/user-attachments/assets/fake-{path.name}",
            }
            for path in paths
        ],
    }


def test_an_image_path_outside_the_cages_roots_is_refused(
    run_action: RunAction, stub_log: Path, tmp_path: Path
) -> None:
    """The image_upload action refuses a file that no root of the cage holds.

    The refusal holds images, so the core takes it as the action's result.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    shot = outside / "shot.png"
    shot.write_bytes(b"png")

    outcome = run_action(
        "image_upload",
        {"repo": "o/n", "images": [{"path": str(shot)}]},
        roots=[Root(path=str(stub_log.parent), mode="rw")],
        env={**LISTED, "GH_STUB_LOG": str(stub_log)},
    )

    assert outcome.content == {
        "exit_code": 2,
        "stdout": "",
        "stderr": (
            f"github plugin refused: image_upload path '{shot}' "
            "resolves outside the grant's roots\n"
        ),
        "images": [],
    }
    assert not stub_log.exists()

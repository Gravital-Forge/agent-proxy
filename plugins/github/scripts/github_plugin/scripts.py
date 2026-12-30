"""The script actions: each takes its JSON input and returns an exit code and streams.

pr_create and pr_edit add the pull request that gh names, and image_upload adds
the link of the image that it uploaded.
"""

import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from email.message import Message
from pathlib import Path
from typing import IO, NotRequired, TypedDict

from github_plugin import attachments, repos

REFUSAL_EXIT = 2
REFUSAL_PREFIX = "github plugin refused: "
DEFAULT_VIEW_FIELDS = "number,title,url,headRefName,state,statusCheckRollup"
API_URL = "https://api.github.com"
USER_AGENT = "agent-proxy-github-plugin"
CREDENTIAL_ENV_NAME = "GH_TOKEN"
VISIBLE_ASCII = re.compile(r"[\x21-\x7e]+")
LOG_URL_TIMEOUT_SECONDS = 30
REASON_BODY_CHARACTERS = 200
FAILED_JOB_ID = re.compile(r"/actions/runs/\d+/job/(\d+)")
PULL_REQUEST_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/(\d+)")
TAG_NAMES_JQ = '.[].ref | ltrimstr("refs/tags/")'
RERUN_EVENTS_ENV_NAME = "GITHUB_RERUN_EVENTS"
EVENT_NAME = re.compile(r"[a-z_]+")
RUN_EVENT_JQ = '.event // ""'
MERGE_HEAD_PREFIXES_ENV_NAME = "GITHUB_MERGE_HEAD_PREFIXES"
MERGE_METHOD_ENV_NAME = "GITHUB_MERGE_METHOD"
BRANCH_PREFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
MERGE_METHODS = ("squash", "merge", "rebase")
PR_HEAD_JQ = (
    "{state, head_ref: .head.ref, head_sha: .head.sha, "
    "head_repo: .head.repo.full_name, base_repo: .base.repo.full_name}"
)
# The token types gh's own attachment upload accepts, and the permissions it
# takes for write access.
USER_TOKEN_PREFIXES = ("ghp_", "github_pat_", "gho_", "ghu_")
WRITE_PERMISSIONS = ("ADMIN", "MAINTAIN", "WRITE")
UPLOAD_TARGET_QUERY = (
    "query UploadTarget($owner: String!, $name: String!) {"
    " repository(owner: $owner, name: $name) { databaseId viewerPermission } }"
)
IMAGE_UPLOAD_URL = "https://uploads.github.com/user-attachments/assets"
ASSET_URL = re.compile(r"https://github\.com/user-attachments/assets/[A-Za-z0-9._-]+")
IMAGE_CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}
MEBIBYTE = 1024 * 1024
IMAGE_SIZE_LIMIT_MIB = 10


class RefusalError(Exception):
    """A call the plugin refuses; the message is the reason."""


class LogUrlError(Exception):
    """A job's log URL could not be read; the message is the reason."""


class ScriptResult(TypedDict):
    exit_code: int
    stdout: str
    stderr: str


class PullRequestResult(ScriptResult):
    pr_url: NotRequired[str]
    pr_number: NotRequired[int]


class ImageUploadResult(ScriptResult):
    url: NotRequired[str]


class AttachEntry(TypedDict):
    path: str
    alt: NotRequired[str]


class CreateInput(TypedDict):
    repo: str
    base: str
    head: str
    title: str
    body: str
    attach: NotRequired[list[AttachEntry]]


class EditInput(TypedDict):
    repo: str
    pr_number: float
    title: NotRequired[str]
    body: NotRequired[str]
    base: NotRequired[str]
    attach: NotRequired[list[AttachEntry]]


class ViewInput(TypedDict):
    repo: str
    pr: str
    fields: NotRequired[str]


class NumberInput(TypedDict):
    repo: str
    pr_number: float


class ReplyInput(TypedDict):
    repo: str
    pr_number: float
    body: str
    comment_id: NotRequired[float]


class CloseInput(TypedDict):
    repo: str
    pr_number: float
    comment: NotRequired[str]
    delete_branch: NotRequired[bool]


class JobLogInput(TypedDict):
    repo: str
    job_id: float


class TagListInput(TypedDict):
    repo: str
    prefix: str


class TagCreateInput(TypedDict):
    repo: str
    tag: str
    sha: str


class RunRerunInput(TypedDict):
    repo: str
    run_id: float
    failed_only: NotRequired[bool]


class PrMergeInput(TypedDict):
    repo: str
    pr_number: float
    head_sha: str


class ImageUploadInput(TypedDict):
    """image is the path at which the core mounts the uploaded file."""

    repo: str
    image: str
    name: str


@dataclass(frozen=True)
class PullRequestHead:
    """What pr_merge reads of a pull request before it merges."""

    state: str
    head_ref: str
    head_sha: str
    head_repo: str | None
    base_repo: str


def run_gh(args: Sequence[str]) -> ScriptResult:
    """Run gh with args, and return its exit code and streams.

    gh inherits the process environment. Each stream is decoded as UTF-8, a
    byte that is not UTF-8 becoming U+FFFD.
    """
    completed = subprocess.run(  # noqa: S603 - each input is one argv item after gh's subcommand
        ["gh", *args],  # noqa: S607 - the first gh on PATH, so a test's stub can stand in
        capture_output=True,
        check=False,
    )
    return {
        "exit_code": completed.returncode,
        "stdout": completed.stdout.decode("utf-8", errors="replace"),
        "stderr": completed.stderr.decode("utf-8", errors="replace"),
    }


def _decimal(number: float) -> str:
    """Return number as decimal digits, since JSON Schema counts 5.0 an integer."""
    return str(int(number))


def pr_create(arguments: CreateInput) -> PullRequestResult:
    """Open a pull request from head into base, with any attachments."""
    args = [
        "pr",
        "create",
        "--repo",
        arguments["repo"],
        f"--base={arguments['base']}",
        f"--head={arguments['head']}",
        f"--title={arguments['title']}",
        f"--body={arguments['body']}",
    ]
    return _with_pull_request(_run_gh_attaching(args, arguments))


def pr_edit(arguments: EditInput) -> PullRequestResult:
    """Change a pull request's title, body, or base, or attach files to it.

    Each of the three in the input is passed, an empty string included.
    """
    number = _decimal(arguments["pr_number"])
    args = ["pr", "edit", number, "--repo", arguments["repo"]]
    if "title" in arguments:
        args.append(f"--title={arguments['title']}")
    if "body" in arguments:
        args.append(f"--body={arguments['body']}")
    if "base" in arguments:
        args.append(f"--base={arguments['base']}")
    return _with_pull_request(_run_gh_attaching(args, arguments))


def _run_gh_attaching(
    args: Sequence[str], arguments: CreateInput | EditInput
) -> ScriptResult:
    """Run gh with args and an --attach= item for each attach entry in arguments.

    Each item holds a private path, so each stream comes back naming the entry's
    path in its place. Without attach, gh runs with args alone.

    Raises:
        RefusalError: the grant's setting or roots refuse attach, or an entry
            fails a check.
    """
    if "attach" not in arguments:
        return run_gh(args)
    pairs = [(entry["path"], entry.get("alt")) for entry in arguments["attach"]]
    attached = attachments.attach_args(pairs, os.environ)
    result = run_gh([*args, *attached.args])
    return {
        "exit_code": result["exit_code"],
        "stdout": attached.restore(result["stdout"]),
        "stderr": attached.restore(result["stderr"]),
    }


def _with_pull_request(result: ScriptResult) -> PullRequestResult:
    """Return result, adding pr_url and pr_number when stdout names a pull request.

    stdout names one when its last non-empty line is the pull request's URL.
    """
    lines = [line.strip() for line in result["stdout"].splitlines() if line.strip()]
    found = PULL_REQUEST_URL.fullmatch(lines[-1]) if lines else None
    outcome: PullRequestResult = {
        "exit_code": result["exit_code"],
        "stdout": result["stdout"],
        "stderr": result["stderr"],
    }
    if found is not None:
        outcome["pr_url"] = found[0]
        outcome["pr_number"] = int(found[1])
    return outcome


def pr_view(arguments: ViewInput) -> ScriptResult:
    """Show a pull request's fields as JSON, a default set when fields is empty."""
    fields = arguments.get("fields") or DEFAULT_VIEW_FIELDS
    repo = arguments["repo"]
    return run_gh(["pr", "view", arguments["pr"], "--repo", repo, f"--json={fields}"])


def pr_fetch(arguments: NumberInput) -> ScriptResult:
    """Return a pull request's inline comments, reviews, and conversation as JSON.

    The three gh api calls run in order, and the first that fails is the
    result.

    Raises:
        RefusalError: a call exits 0 but prints what is not JSON.
    """
    repo = arguments["repo"]
    number = _decimal(arguments["pr_number"])
    paths = {
        "inline_comments": f"repos/{repo}/pulls/{number}/comments",
        "reviews": f"repos/{repo}/pulls/{number}/reviews",
        "conversation": f"repos/{repo}/issues/{number}/comments",
    }
    fetched: dict[str, object] = {}
    for key, path in paths.items():
        result = run_gh(["api", path])
        if result["exit_code"] != 0:
            return result
        fetched[key] = _decode_json(path, result["stdout"])
    stdout = json.dumps(fetched, separators=(",", ":"))
    return {"exit_code": 0, "stdout": stdout, "stderr": ""}


def _decode_json(path: str, stdout: str) -> object:
    """Return what gh api printed for path, decoded as JSON.

    Raises:
        RefusalError: stdout is not JSON.
    """
    try:
        return json.loads(stdout)
    except (ValueError, RecursionError) as error:
        raise RefusalError(f"gh api {path} did not print JSON") from error


def pr_reply(arguments: ReplyInput) -> ScriptResult:
    """Reply to the inline comment comment_id, or else comment on the pull request."""
    repo = arguments["repo"]
    number = _decimal(arguments["pr_number"])
    if "comment_id" in arguments:
        comment_id = _decimal(arguments["comment_id"])
        path = f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies"
    else:
        path = f"repos/{repo}/issues/{number}/comments"
    return run_gh(["api", "-X", "POST", path, "-f", f"body={arguments['body']}"])


def pr_checks(arguments: NumberInput) -> ScriptResult:
    """Show a pull request's checks, then a signed log URL for each failed job.

    A failed checks call with nothing on stdout is the result. Otherwise each
    failed job adds one line, its log URL or the reason it has none, and the
    result keeps the checks call's exit code and stderr.

    Raises:
        RefusalError: a job failed and GH_TOKEN is unset or empty, or holds
            a character that is not visible ASCII.
    """
    repo = arguments["repo"]
    number = _decimal(arguments["pr_number"])
    checks = run_gh(["pr", "checks", number, "--repo", repo])
    if checks["exit_code"] != 0 and not checks["stdout"]:
        return checks
    log_lines = [
        _job_log_line(repo, job_id) for job_id in _failed_job_ids(checks["stdout"])
    ]
    stdout = checks["stdout"]
    if log_lines and not stdout.endswith("\n"):
        stdout += "\n"
    return {
        "exit_code": checks["exit_code"],
        "stdout": stdout + "".join(log_lines),
        "stderr": checks["stderr"],
    }


def _failed_job_ids(checks_stdout: str) -> list[int]:
    """Return each failing check's job ID, once, in first-seen order."""
    job_ids: dict[int, None] = {}
    for line in checks_stdout.splitlines():
        found = FAILED_JOB_ID.search(line)
        if found and "fail" in line.lower():
            job_ids[int(found.group(1))] = None
    return list(job_ids)


def _job_log_line(repo: str, job_id: int) -> str:
    """Return the line naming a failed job's log URL, or why it has none."""
    try:
        url = job_log_location(repo, job_id)
    except LogUrlError as error:
        return f"Failed job {job_id} log unavailable: {error}\n"
    return f"Failed job {job_id} log: {url}\n"


def job_log_url(arguments: JobLogInput) -> ScriptResult:
    """Return a fresh signed URL to a job's log, or the reason there is none."""
    try:
        url = job_log_location(arguments["repo"], arguments["job_id"])
    except LogUrlError as error:
        return {"exit_code": 1, "stdout": "", "stderr": f"{error}\n"}
    return {"exit_code": 0, "stdout": f"{url}\n", "stderr": ""}


class _KeepRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect handler that follows nothing, so a 3xx raises HTTPError."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> None:
        """Decline every redirect."""


def job_log_location(repo: str, job_id: float) -> str:
    """Return the signed URL GitHub redirects a job's log request to.

    The redirect is not followed: its host lies outside a grant that names
    only GitHub's API, and the agent fetches the URL itself. The opener keeps
    urllib's proxy handler, which reads HTTPS_PROXY, and its default TLS
    context, which reads SSL_CERT_FILE.

    Raises:
        RefusalError: GH_TOKEN is unset or empty, or holds a character that
            is not visible ASCII.
        LogUrlError: the answer is not a redirect with a Location, or the
            request failed.
    """
    token = _token()
    path = f"/repos/{repo}/actions/jobs/{_decimal(job_id)}/logs"
    request = urllib.request.Request(  # noqa: S310 - the URL is built from the API_URL constant
        f"{API_URL}{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        },
    )
    opener = urllib.request.build_opener(_KeepRedirect())
    try:
        return _unfollowed_location(opener, request, path)
    except (OSError, http.client.HTTPException) as error:
        raise LogUrlError(f"GET {path} failed: {error}") from error


def _token() -> str:
    """Return GH_TOKEN without the whitespace around it.

    A CR or an LF in a header makes http.client raise an error that quotes
    the whole header, token included.

    Raises:
        RefusalError: GH_TOKEN is unset or empty, or holds a character that
            is not visible ASCII. The reason never quotes the token.
    """
    token = os.environ.get(CREDENTIAL_ENV_NAME, "").strip()
    if not token:
        raise RefusalError(f"{CREDENTIAL_ENV_NAME} is not set")
    if not VISIBLE_ASCII.fullmatch(token):
        raise RefusalError(
            f"{CREDENTIAL_ENV_NAME} holds a character that is not visible ASCII"
        )
    return token


def _unfollowed_location(
    opener: urllib.request.OpenerDirector, request: urllib.request.Request, path: str
) -> str:
    """Send request through opener, and return the Location it redirects to.

    Raises:
        LogUrlError: the answer is not a redirect with a Location.
    """
    try:
        response = opener.open(request, timeout=LOG_URL_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as answer:
        with answer:
            return _redirect_location(path, answer)
    with response:
        raise LogUrlError(_answer_reason(path, response.status, response.read()))


def _redirect_location(path: str, answer: urllib.error.HTTPError) -> str:
    """Return the Location of the redirect GET path answered with.

    Raises:
        LogUrlError: the answer is not a 3xx with a Location.
    """
    location = answer.headers.get("Location")
    if 300 <= answer.code < 400 and location:
        return location
    raise LogUrlError(_answer_reason(path, answer.code, answer.read()))


def _answer_reason(path: str, status: int, body: bytes) -> str:
    """Return why an answer to GET path is not a log URL."""
    text = body.decode("utf-8", errors="replace")[:REASON_BODY_CHARACTERS]
    return f"GET {path} answered {status}: {text}"


def tag_list(arguments: TagListInput) -> ScriptResult:
    """Print the name of each tag that starts with prefix, one per line.

    gh follows every page of GitHub's matching refs. An empty prefix matches
    every tag.
    """
    path = f"repos/{arguments['repo']}/git/matching-refs/tags/{arguments['prefix']}"
    return run_gh(["api", "--paginate", "--jq", TAG_NAMES_JQ, path])


def tag_create(arguments: TagCreateInput) -> ScriptResult:
    """Create the lightweight tag at the commit sha, or fail if the tag exists."""
    path = f"repos/{arguments['repo']}/git/refs"
    return run_gh(
        [
            "api",
            "-X",
            "POST",
            path,
            "-f",
            f"ref=refs/tags/{arguments['tag']}",
            "-f",
            f"sha={arguments['sha']}",
        ]
    )


def _rerun_events(environ: Mapping[str, str]) -> list[str]:
    """Return the event names environ's GITHUB_RERUN_EVENTS lists, in order.

    The value is split on commas, each entry stripped, and empty entries
    dropped.

    Raises:
        RefusalError: the variable is unset, names no entry, or holds an
            entry that is not an event name.
    """
    entries = environ.get(RERUN_EVENTS_ENV_NAME, "").split(",")
    stripped = [entry.strip() for entry in entries if entry.strip()]
    if not stripped:
        raise RefusalError(
            f"{RERUN_EVENTS_ENV_NAME} is not set or names no event; "
            "the grant's env sets it"
        )
    for entry in stripped:
        if not EVENT_NAME.fullmatch(entry):
            raise RefusalError(
                f"{RERUN_EVENTS_ENV_NAME} entry '{entry}' is not an event name "
                "of lowercase letters and underscores"
            )
    return stripped


def run_rerun(arguments: RunRerunInput) -> ScriptResult:
    """Re-run a run, or only its failed jobs, when its event is on the grant's list.

    gh reads the run first. A read that fails is the result, and no re-run is
    sent.

    Raises:
        RefusalError: GITHUB_RERUN_EVENTS is unset or malformed, the read
            prints no event name, or the run's event is not listed.
    """
    events = _rerun_events(os.environ)
    run_id = _decimal(arguments["run_id"])
    run_path = f"repos/{arguments['repo']}/actions/runs/{run_id}"
    read = run_gh(["api", "--jq", RUN_EVENT_JQ, run_path])
    if read["exit_code"] != 0:
        return read
    event = read["stdout"].strip()
    if not EVENT_NAME.fullmatch(event):
        raise RefusalError(f"run {run_id} printed no event name")
    if event not in events:
        raise RefusalError(
            f"run {run_id} was triggered by '{event}', "
            f"which {RERUN_EVENTS_ENV_NAME} does not list"
        )
    endpoint = "rerun-failed-jobs" if arguments.get("failed_only") else "rerun"
    return run_gh(["api", "-X", "POST", f"{run_path}/{endpoint}"])


def _merge_head_prefixes(environ: Mapping[str, str]) -> list[str]:
    """Return the branch prefixes environ's GITHUB_MERGE_HEAD_PREFIXES lists, in order.

    The value is split on commas, each entry stripped, and empty entries
    dropped.

    Raises:
        RefusalError: the variable is unset, names no entry, or holds an
            entry that is not a branch prefix.
    """
    entries = environ.get(MERGE_HEAD_PREFIXES_ENV_NAME, "").split(",")
    stripped = [entry.strip() for entry in entries if entry.strip()]
    if not stripped:
        raise RefusalError(
            f"{MERGE_HEAD_PREFIXES_ENV_NAME} is not set or names no prefix; "
            "the grant's env sets it"
        )
    for entry in stripped:
        if not BRANCH_PREFIX.fullmatch(entry):
            raise RefusalError(
                f"{MERGE_HEAD_PREFIXES_ENV_NAME} entry '{entry}' is not a branch prefix"
            )
    return stripped


def _merge_method(environ: Mapping[str, str]) -> str:
    """Return environ's GITHUB_MERGE_METHOD, stripped.

    Raises:
        RefusalError: the variable is unset or blank, or is not squash,
            merge, or rebase.
    """
    method = environ.get(MERGE_METHOD_ENV_NAME, "").strip()
    if not method:
        raise RefusalError(
            f"{MERGE_METHOD_ENV_NAME} is not set; "
            "the grant's env sets it to squash, merge, or rebase"
        )
    if method not in MERGE_METHODS:
        raise RefusalError(
            f"{MERGE_METHOD_ENV_NAME} '{method}' is not squash, merge, or rebase"
        )
    return method


def pull_request_head(number: str, stdout: str) -> PullRequestHead:
    """Return the head that pr_merge's read of pull request number printed.

    Raises:
        RefusalError: stdout is not a JSON object of a string state, head_ref,
            head_sha, and base_repo, and a string or null head_repo.
    """
    reason = f"pull request {number} printed no head to check"
    try:
        fields = json.loads(stdout)
    except (ValueError, RecursionError) as error:
        raise RefusalError(reason) from error
    match fields:
        case {
            "state": str(state),
            "head_ref": str(head_ref),
            "head_sha": str(head_sha),
            "head_repo": str() | None as head_repo,
            "base_repo": str(base_repo),
        }:
            return PullRequestHead(state, head_ref, head_sha, head_repo, base_repo)
    raise RefusalError(reason)


def _check_mergeable(
    number: str, head: PullRequestHead, prefixes: Sequence[str], head_sha: str
) -> None:
    """Refuse a pull request by the first check it fails, or else return.

    A fork's pull request is refused whatever its head branch, because a fork
    names its branches freely.

    Raises:
        RefusalError: the pull request is not open, comes from another
            repository, has a head branch no prefix starts, or has a head
            other than head_sha.
    """
    if head.state != "open":
        raise RefusalError(f"pull request {number} is {head.state}, not open")
    if head.head_repo != head.base_repo:
        raise RefusalError(f"pull request {number} comes from another repository")
    if not head.head_ref.startswith(tuple(prefixes)):
        raise RefusalError(
            f"pull request {number} has the head branch '{head.head_ref}', "
            f"which {MERGE_HEAD_PREFIXES_ENV_NAME} does not cover"
        )
    if head.head_sha != head_sha:
        raise RefusalError(
            f"pull request {number} has the head {head.head_sha}, not head_sha"
        )


def pr_merge(arguments: PrMergeInput) -> ScriptResult:
    """Merge a pull request at head_sha by the grant's method, when the grant covers it.

    gh reads the pull request first. A read that fails is the result, and no
    merge is sent. The merge names head_sha, so GitHub refuses it when the head
    moved after the read.

    Raises:
        RefusalError: GITHUB_MERGE_HEAD_PREFIXES or GITHUB_MERGE_METHOD is
            unset or malformed, the read prints no head, or the pull request
            fails a check before the merge.
    """
    prefixes = _merge_head_prefixes(os.environ)
    method = _merge_method(os.environ)
    number = _decimal(arguments["pr_number"])
    pr_path = f"repos/{arguments['repo']}/pulls/{number}"
    read = run_gh(["api", "--jq", PR_HEAD_JQ, pr_path])
    if read["exit_code"] != 0:
        return read
    head = pull_request_head(number, read["stdout"])
    _check_mergeable(number, head, prefixes, arguments["head_sha"])
    return run_gh(
        [
            "api",
            "-X",
            "PUT",
            f"{pr_path}/merge",
            "-f",
            f"sha={arguments['head_sha']}",
            "-f",
            f"merge_method={method}",
        ]
    )


def image_upload(arguments: ImageUploadInput) -> ImageUploadResult:
    """Upload the image to the repository's attachments, and return its link as url.

    The token, the name, and the file's size pass their checks before gh runs.
    gh then reads the repository, and a read that fails is the result. The
    stderr of an upload that fails names the image.

    Raises:
        RefusalError: GH_TOKEN is not a user's token, the name or the size
            fails its check, or the read shows no repository that the token's
            user can write to.
    """
    repo, image, name = arguments["repo"], arguments["image"], arguments["name"]
    _check_user_token()
    content_type = _image_content_type(name)
    _check_image_size(image, name)
    read = _read_upload_target(repo)
    if read["exit_code"] != 0:
        return {**read}
    repository_id = writable_repository_id(repo, read["stdout"])
    answer = _upload_image(image, name, content_type, repository_id)
    url = asset_url(answer["stdout"]) if answer["exit_code"] == 0 else None
    if url is None:
        return {**_failed_upload(name, answer)}
    return {"exit_code": 0, "stdout": "", "stderr": "", "url": url}


def _check_user_token() -> None:
    """Return if GH_TOKEN is of a type that GitHub takes an upload from.

    Raises:
        RefusalError: GH_TOKEN is unusable, or is not a user's token.
    """
    if not _token().startswith(USER_TOKEN_PREFIXES):
        raise RefusalError(
            f"{CREDENTIAL_ENV_NAME} is not a user's token, "
            "and GitHub takes an image only from one"
        )


def _image_content_type(name: str) -> str:
    """Return the content type that the extension of name, in any case, gives.

    Raises:
        RefusalError: name lacks an image's extension.
    """
    content_type = IMAGE_CONTENT_TYPES.get(Path(name).suffix.lower().removeprefix("."))
    if content_type is None:
        *others, last = IMAGE_CONTENT_TYPES
        raise RefusalError(
            f"image_upload name '{name}' is not a {', '.join(others)}, or {last} file"
        )
    return content_type


def _check_image_size(image: str, name: str) -> None:
    """Return if the file at image is not empty and is within the size limit.

    gh judges the size of an attached file itself, but not that of gh api's
    input.

    Raises:
        RefusalError: the file is empty or over the limit. The reason gives name.
    """
    size = Path(image).stat().st_size
    if size == 0:
        raise RefusalError(f"image_upload image '{name}' is empty")
    if size > IMAGE_SIZE_LIMIT_MIB * MEBIBYTE:
        raise RefusalError(
            f"image_upload image '{name}' is over {IMAGE_SIZE_LIMIT_MIB} MiB"
        )


def _read_upload_target(repo: str) -> ScriptResult:
    """Return gh's read of repo's numeric ID and of the user's permission on it."""
    owner, _, name = repo.partition("/")
    return run_gh(
        [
            "api",
            "graphql",
            "-f",
            f"query={UPLOAD_TARGET_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "--jq",
            ".data.repository",
        ]
    )


def writable_repository_id(repo: str, stdout: str) -> int:
    """Return the ID that image_upload's read of repo printed.

    Raises:
        RefusalError: stdout is not a JSON object of a positive integer
            databaseId and a string viewerPermission, or the permission gives
            no write access.
    """
    reason = f"repository '{repo}' printed no ID and permission to check"
    try:
        fields = json.loads(stdout)
    except (ValueError, RecursionError) as error:
        raise RefusalError(reason) from error
    match fields:
        # JSON's true is an int in Python, and True is above 0.
        case {
            "databaseId": int(repository_id),
            "viewerPermission": str(permission),
        } if repository_id > 0 and repository_id is not True:
            if permission in WRITE_PERMISSIONS:
                return repository_id
            raise RefusalError(
                f"the token's user has {permission} on repository '{repo}', "
                "and an upload needs write access"
            )
    raise RefusalError(reason)


def _upload_image(
    image: str, name: str, content_type: str, repository_id: int
) -> ScriptResult:
    """Return gh's result for the upload of the file at image, as name.

    The request is the one gh's own attachment upload sends. The query is
    encoded whole, because gh replaces a placeholder such as {owner} in the
    argument.
    """
    query = urllib.parse.urlencode(
        {
            "name": name,
            "content_type": content_type,
            "repository_id": repository_id,
        }
    )
    return run_gh(
        [
            "api",
            "-X",
            "POST",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            "Content-Type: application/octet-stream",
            "--input",
            image,
            f"{IMAGE_UPLOAD_URL}?{query}",
        ]
    )


def asset_url(stdout: str) -> str | None:
    """Return the asset link in GitHub's answer to an upload, or None without one."""
    try:
        answer = json.loads(stdout)
    except (ValueError, RecursionError):
        return None
    match answer:
        case {"url": str(url)} if ASSET_URL.fullmatch(url):
            return url
    return None


def _failed_upload(name: str, answer: ScriptResult) -> ScriptResult:
    """Return the result for the image name, whose upload's answer gave no link."""
    reason = answer["stderr"]
    if answer["exit_code"] == 0:
        reason = "GitHub's answer holds no asset URL\n"
    return {
        "exit_code": answer["exit_code"] or 1,
        "stdout": answer["stdout"],
        "stderr": f"could not upload {name}: {reason}",
    }


def pr_close(arguments: CloseInput) -> ScriptResult:
    """Close a pull request, with comment when it is not empty.

    With delete_branch, gh also deletes the pull request's branch.
    """
    number = _decimal(arguments["pr_number"])
    args = ["pr", "close", number, "--repo", arguments["repo"]]
    if arguments.get("comment"):
        args.append(f"--comment={arguments['comment']}")
    if arguments.get("delete_branch"):
        args.append("--delete-branch")
    return run_gh(args)


# Each takes its own input type, which the core validated against the action's
# input_schema before the cage started.
ACTIONS: Mapping[str, Callable[..., ScriptResult]] = {
    "pr_create": pr_create,
    "pr_edit": pr_edit,
    "pr_view": pr_view,
    "pr_fetch": pr_fetch,
    "pr_reply": pr_reply,
    "pr_checks": pr_checks,
    "pr_close": pr_close,
    "job_log_url": job_log_url,
    "tag_list": tag_list,
    "tag_create": tag_create,
    "run_rerun": run_rerun,
    "pr_merge": pr_merge,
    "image_upload": image_upload,
}


def run_script(name: str, stdin: bytes) -> ScriptResult:
    """Run the script action name on the JSON input stdin holds.

    The input's repo must be in the process environment's GITHUB_REPOS. A
    refusal is returned as the result: exit code 2, no stdout, and the
    refusal's reason on stderr.
    """
    arguments = json.loads(stdin)
    try:
        repos.check_repo(arguments["repo"], repos.allowed_repos(os.environ))
        return ACTIONS[name](arguments)
    except RefusalError as refusal:
        return {
            "exit_code": REFUSAL_EXIT,
            "stdout": "",
            "stderr": f"{REFUSAL_PREFIX}{refusal}\n",
        }

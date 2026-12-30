import re
from datetime import timedelta
from pathlib import Path

import pytest
from agent_proxy.config import EnvMount
from agent_proxy.plugins import (
    CommandAction,
    Manifest,
    Parameter,
    ScriptAction,
    parse_manifest,
)
from agent_proxy.runner import InputError, form_argv, validate_input
from github_plugin import scripts

MANIFEST_PATH = Path(__file__).parents[2] / "manifest.json"
DOCKERFILE_PATH = Path(__file__).parents[2] / "Dockerfile"
GH_CAGE_LINK = "ln -s /plugin/entry /usr/local/bin/gh-cage"
LINKED_ACTIONS = re.compile(r"for action in ([^;]+); do")
MANIFEST_ACTIONS = {
    "pr_create",
    "pr_edit",
    "pr_view",
    "pr_list",
    "pr_fetch",
    "pr_reply",
    "pr_checks",
    "pr_close",
    "run_view",
    "run_list",
    "job_log_url",
    "tag_list",
    "tag_create",
    "run_rerun",
    "pr_merge",
    "image_upload",
}
GH_TOKEN = (EnvMount(env="GH_TOKEN"),)
MINUTE = timedelta(seconds=60)
REPO = Parameter(name="repo", placement="flag", flag="--repo")
REPO_PROPERTY = {
    "type": "string",
    "pattern": "^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]*[A-Za-z0-9_-][A-Za-z0-9_.-]*$",
}
# No leading '-', no http: or https: scheme in any case, no '://', not empty.
PR_PATTERN = r"^(?!-)(?![Hh][Tt][Tt][Pp][Ss]?:)(?![\s\S]*://)[\s\S]"
NUMBER_PROPERTY = {"type": "integer", "minimum": 1}
PREFIX_PROPERTY = {
    "type": "string",
    "pattern": r"^(?![\s\S]*(\.\.|\n))[A-Za-z0-9._/+-]*$",
}
TAG_PROPERTY = {
    "type": "string",
    "pattern": r"^(?![\s\S]*(\.\.|\n))[A-Za-z0-9][A-Za-z0-9._/+-]*$",
}
SHA_PROPERTY = {"type": "string", "pattern": r"^(?![\s\S]*\n)[0-9a-f]{40}$"}
SHA = "0123456789abcdef0123456789abcdef01234567"
TEXT_PROPERTY = {"type": "string"}
NON_EMPTY_PROPERTY = {"type": "string", "minLength": 1}
FLAG_PROPERTY = {"type": "boolean"}
ATTACH_PROPERTY = {
    "type": "array",
    "minItems": 1,
    "maxItems": 50,
    "items": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": "^/[^#]*$"},
            "alt": {"type": "string", "pattern": "^[^#]*$"},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
}
IMAGES_PROPERTY = {
    "type": "array",
    "minItems": 1,
    "maxItems": 50,
    "items": {
        "type": "object",
        "properties": {"path": {"type": "string", "pattern": "^/"}},
        "required": ["path"],
        "additionalProperties": False,
    },
}
# Each command action's argv, which starts gh-cage, and its parameters in order.
COMMAND_ACTIONS: dict[str, tuple[tuple[str, ...], tuple[Parameter, ...]]] = {
    "pr_list": (
        ("gh-cage", "pr", "list", "--json", "number,title,url,headRefName,state"),
        (REPO, Parameter(name="head", placement="flag", flag="--head")),
    ),
    "run_view": (
        ("gh-cage", "run", "view"),
        (
            Parameter(name="run_id", placement="positional", flag=None),
            REPO,
            Parameter(name="log_failed", placement="flag", flag="--log-failed"),
        ),
    ),
    "run_list": (("gh-cage", "run", "list"), (REPO,)),
}
SCRIPT_TIMEOUTS = {
    "pr_create": timedelta(minutes=10),
    "pr_edit": timedelta(minutes=10),
    "pr_view": MINUTE,
    "pr_fetch": timedelta(minutes=3),
    "pr_reply": MINUTE,
    "pr_checks": timedelta(minutes=5),
    "pr_close": MINUTE,
    "job_log_url": MINUTE,
    "tag_list": MINUTE,
    "tag_create": MINUTE,
    "run_rerun": MINUTE,
    "pr_merge": MINUTE,
    "image_upload": timedelta(minutes=10),
}
SCRIPT_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "exit_code": {"type": "integer"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
    },
    "required": ["exit_code", "stdout", "stderr"],
    "additionalProperties": False,
}
PULL_REQUEST_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "exit_code": {"type": "integer"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "pr_url": {"type": "string"},
        "pr_number": {"type": "integer"},
    },
    "required": ["exit_code", "stdout", "stderr"],
    "additionalProperties": False,
}
IMAGE_UPLOAD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "exit_code": {"type": "integer"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "images": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "url": {"type": "string"}},
                "required": ["path", "url"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["exit_code", "stdout", "stderr", "images"],
    "additionalProperties": False,
}
# pr_create and pr_edit add the pull request their stdout names, and
# image_upload adds the images it uploaded.
OUTPUT_SCHEMAS = dict.fromkeys(SCRIPT_TIMEOUTS, SCRIPT_OUTPUT_SCHEMA) | {
    "pr_create": PULL_REQUEST_OUTPUT_SCHEMA,
    "pr_edit": PULL_REQUEST_OUTPUT_SCHEMA,
    "image_upload": IMAGE_UPLOAD_OUTPUT_SCHEMA,
}
# Each action's input properties, and the properties it requires.
INPUTS: dict[str, tuple[dict[str, dict[str, object]], set[str]]] = {
    "pr_create": (
        {
            "repo": REPO_PROPERTY,
            "base": NON_EMPTY_PROPERTY,
            "head": NON_EMPTY_PROPERTY,
            "title": NON_EMPTY_PROPERTY,
            "body": TEXT_PROPERTY,
            "attach": ATTACH_PROPERTY,
        },
        {"repo", "base", "head", "title", "body"},
    ),
    "pr_edit": (
        {
            "repo": REPO_PROPERTY,
            "pr_number": NUMBER_PROPERTY,
            "title": TEXT_PROPERTY,
            "body": TEXT_PROPERTY,
            "base": TEXT_PROPERTY,
            "attach": ATTACH_PROPERTY,
        },
        {"repo", "pr_number"},
    ),
    "pr_view": (
        {
            "repo": REPO_PROPERTY,
            "pr": {"type": "string", "pattern": PR_PATTERN},
            "fields": TEXT_PROPERTY,
        },
        {"repo", "pr"},
    ),
    "pr_list": ({"repo": REPO_PROPERTY, "head": NON_EMPTY_PROPERTY}, {"repo"}),
    "pr_fetch": (
        {"repo": REPO_PROPERTY, "pr_number": NUMBER_PROPERTY},
        {"repo", "pr_number"},
    ),
    "pr_reply": (
        {
            "repo": REPO_PROPERTY,
            "pr_number": NUMBER_PROPERTY,
            "body": TEXT_PROPERTY,
            "comment_id": NUMBER_PROPERTY,
        },
        {"repo", "pr_number", "body"},
    ),
    "pr_checks": (
        {"repo": REPO_PROPERTY, "pr_number": NUMBER_PROPERTY},
        {"repo", "pr_number"},
    ),
    "pr_close": (
        {
            "repo": REPO_PROPERTY,
            "pr_number": NUMBER_PROPERTY,
            "comment": TEXT_PROPERTY,
            "delete_branch": FLAG_PROPERTY,
        },
        {"repo", "pr_number"},
    ),
    "job_log_url": (
        {"repo": REPO_PROPERTY, "job_id": NUMBER_PROPERTY},
        {"repo", "job_id"},
    ),
    "tag_list": (
        {"repo": REPO_PROPERTY, "prefix": PREFIX_PROPERTY},
        {"repo", "prefix"},
    ),
    "tag_create": (
        {"repo": REPO_PROPERTY, "tag": TAG_PROPERTY, "sha": SHA_PROPERTY},
        {"repo", "tag", "sha"},
    ),
    "run_rerun": (
        {
            "repo": REPO_PROPERTY,
            "run_id": NUMBER_PROPERTY,
            "failed_only": FLAG_PROPERTY,
        },
        {"repo", "run_id"},
    ),
    "pr_merge": (
        {
            "repo": REPO_PROPERTY,
            "pr_number": NUMBER_PROPERTY,
            "head_sha": SHA_PROPERTY,
        },
        {"repo", "pr_number", "head_sha"},
    ),
    "image_upload": (
        {"repo": REPO_PROPERTY, "images": IMAGES_PROPERTY},
        {"repo", "images"},
    ),
    "run_view": (
        {
            "repo": REPO_PROPERTY,
            "run_id": NUMBER_PROPERTY,
            "log_failed": FLAG_PROPERTY,
        },
        {"repo", "run_id"},
    ),
    "run_list": ({"repo": REPO_PROPERTY}, {"repo"}),
}


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    """The plugin's manifest.json, parsed as the core parses describe's output."""
    return parse_manifest(MANIFEST_PATH.read_bytes())


def _properties(action: CommandAction | ScriptAction) -> dict[str, dict[str, object]]:
    properties = action.input_schema.get("properties", {})
    assert isinstance(properties, dict)
    return properties


def _required(action: CommandAction | ScriptAction) -> set[str]:
    required = action.input_schema.get("required", [])
    assert isinstance(required, list)
    return set(required)


def test_manifest_parses_with_no_warning(manifest: Manifest) -> None:
    """The core parses manifest.json and warns of nothing."""
    assert manifest.warnings() == ()


def test_manifest_declares_every_action(manifest: Manifest) -> None:
    """The manifest declares each GitHub action this plugin serves, and no other."""
    assert set(manifest.actions) == MANIFEST_ACTIONS


@pytest.mark.parametrize("name", sorted(COMMAND_ACTIONS))
def test_command_action_runs_its_gh_words(manifest: Manifest, name: str) -> None:
    """Each command action runs gh-cage with its gh words, no pass-through."""
    argv, parameters = COMMAND_ACTIONS[name]
    action = manifest.actions[name]

    assert isinstance(action, CommandAction)
    assert (
        action.argv,
        action.parameters,
        action.passthrough_args,
        action.credentials,
        action.timeout,
    ) == (argv, parameters, False, GH_TOKEN, MINUTE)


@pytest.mark.parametrize("name", sorted(SCRIPT_TIMEOUTS))
def test_script_action_runs_its_executable(manifest: Manifest, name: str) -> None:
    """Each script action runs /plugin/bin/<name> with GH_TOKEN, timeout, and schema."""
    action = manifest.actions[name]

    assert isinstance(action, ScriptAction)
    assert (
        action.executable,
        action.credentials,
        action.timeout,
        action.output_schema,
    ) == (
        f"/plugin/bin/{name}",
        GH_TOKEN,
        SCRIPT_TIMEOUTS[name],
        OUTPUT_SCHEMAS[name],
    )


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_action_states_its_input(manifest: Manifest, name: str) -> None:
    """Each action states its properties and requires its own."""
    properties, required = INPUTS[name]
    action = manifest.actions[name]

    assert (_properties(action), _required(action)) == (properties, required)


def test_every_action_refuses_an_unknown_member(manifest: Manifest) -> None:
    """Every input_schema is an object that sets additionalProperties to false."""
    offenders = [
        name
        for name, action in manifest.actions.items()
        if action.input_schema.get("type") != "object"
        or action.input_schema.get("additionalProperties") is not False
    ]

    assert offenders == []


def test_pr_edit_requires_one_field_to_change(manifest: Manifest) -> None:
    """The pr_edit schema requires at least one of title, body, base, and attach."""
    assert manifest.actions["pr_edit"].input_schema.get("anyOf") == [
        {"required": ["title"]},
        {"required": ["body"]},
        {"required": ["base"]},
        {"required": ["attach"]},
    ]


@pytest.mark.parametrize(
    ("name", "arguments", "argv"),
    [
        (
            "pr_list",
            {"repo": "o/n", "head": "task/x"},
            (
                "gh-cage",
                "pr",
                "list",
                "--json",
                "number,title,url,headRefName,state",
                "--repo",
                "o/n",
                "--head",
                "task/x",
            ),
        ),
        (
            "pr_list",
            {"repo": "o/n"},
            (
                "gh-cage",
                "pr",
                "list",
                "--json",
                "number,title,url,headRefName,state",
                "--repo",
                "o/n",
            ),
        ),
        (
            "run_view",
            {"repo": "o/n", "run_id": 42, "log_failed": True},
            ("gh-cage", "run", "view", "42", "--repo", "o/n", "--log-failed"),
        ),
        (
            "run_view",
            {"repo": "o/n", "run_id": 42},
            ("gh-cage", "run", "view", "42", "--repo", "o/n"),
        ),
        ("run_list", {"repo": "o/n"}, ("gh-cage", "run", "list", "--repo", "o/n")),
    ],
)
def test_command_action_forms_its_argv(
    manifest: Manifest,
    name: str,
    arguments: dict[str, object],
    argv: tuple[str, ...],
) -> None:
    """A full and a minimal input each form the argv the action table gives."""
    action = manifest.actions[name]
    assert isinstance(action, CommandAction)

    validate_input(action, arguments)

    assert form_argv(action, arguments) == argv


@pytest.mark.parametrize("repo", ["o", "-o/n", "o/n/x", "o/..", "o/."])
def test_repo_pattern_refuses_a_value_that_is_not_owner_and_name(
    manifest: Manifest, repo: str
) -> None:
    """The repo pattern every action shares refuses a malformed owner/name."""
    with pytest.raises(InputError):
        validate_input(manifest.actions["run_list"], {"repo": repo})


@pytest.mark.parametrize("repo", ["o/n", "my-org/my.repo_1"])
def test_repo_pattern_accepts_an_owner_and_name(manifest: Manifest, repo: str) -> None:
    """The repo pattern every action shares accepts dashes, dots, and underscores."""
    validate_input(manifest.actions["run_list"], {"repo": repo})


@pytest.mark.parametrize(
    "pr",
    [
        "https://github.com/other/repo/pull/1",
        "http://github.com/other/repo/pull/1",
        "HTTPS://github.com/other/repo/pull/1",
        "hTtP:github.com/other/repo/pull/1",
        "https:x",
        "Http:",
        "ssh://github.com/other/repo/pull/1",
        "task/x://y",
        "-x",
        "--repo=other/repo",
        "",
    ],
)
def test_pr_view_refuses_a_url_an_option_or_nothing_as_pr(
    manifest: Manifest, pr: str
) -> None:
    """An http: or https: scheme in any case, a '://', a leading '-', or '' fails."""
    with pytest.raises(InputError):
        validate_input(manifest.actions["pr_view"], {"repo": "o/n", "pr": pr})


@pytest.mark.parametrize(
    "pr",
    [
        "12",
        "#12",
        "task/x",
        "owner:task/x",
        "httpx",
        "github.com/other/repo/pull/1",
        " https:x",
    ],
)
def test_pr_view_accepts_a_number_or_a_branch_as_pr(
    manifest: Manifest, pr: str
) -> None:
    """A number, #12, a branch, owner:branch, and a value with no scheme pass."""
    validate_input(manifest.actions["pr_view"], {"repo": "o/n", "pr": pr})


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("pr_edit", {"pr_number": 5}),
        ("pr_view", {"pr": "-x"}),
        ("pr_close", {"pr_number": 0}),
        ("job_log_url", {"job_id": 0}),
        ("pr_create", {"base": "main", "head": "", "title": "t", "body": "b"}),
        ("pr_close", {"pr_number": 5, "force": True}),
        ("tag_list", {}),
        ("tag_list", {"prefix": "v", "force": True}),
        *[
            ("tag_list", {"prefix": prefix})
            for prefix in ("../heads", "v0..1", "v?x", "v#x", "v%2e", "v x", "v\n")
        ],
        *[
            ("tag_create", {"tag": tag, "sha": SHA})
            for tag in (
                "-v1",
                ".v1",
                "/v1",
                "../heads/main",
                "v0..1",
                "v 1",
                "v1\n",
                "",
            )
        ],
        *[
            ("tag_create", {"tag": "v1", "sha": sha})
            for sha in (SHA[:39], SHA + "0", SHA.upper(), "g" * 40, SHA + "\n")
        ],
        ("tag_create", {"tag": "v1", "sha": SHA, "force": True}),
        ("run_rerun", {}),
        *[("run_rerun", {"run_id": run_id}) for run_id in (0, -1, 1.5, "11", None)],
        ("run_rerun", {"run_id": 11, "failed_only": "true"}),
        ("run_rerun", {"run_id": 11, "force": True}),
        ("pr_merge", {"pr_number": 31}),
        ("pr_merge", {"head_sha": SHA}),
        *[
            ("pr_merge", {"pr_number": pr_number, "head_sha": SHA})
            for pr_number in (0, -1, 1.5, "31", None)
        ],
        *[
            ("pr_merge", {"pr_number": 31, "head_sha": sha})
            for sha in (
                SHA[:39],
                SHA + "0",
                SHA.upper(),
                SHA[:39] + "A",
                "g" * 40,
                SHA + "\n",
                "",
            )
        ],
        ("pr_merge", {"pr_number": 31, "head_sha": SHA, "merge_method": "merge"}),
    ],
)
def test_action_refuses_an_input_outside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """No field to edit, an option as pr, a zero number, or a stray member fails.

    A tag action also refuses a prefix, a tag, or a sha outside its pattern. The
    run_rerun action refuses a run_id below 1 or not an integer, and a failed_only
    that is not a boolean. The pr_merge action refuses a missing member, a
    pr_number below 1 or not an integer, and a head_sha outside its pattern.
    """
    with pytest.raises(InputError):
        validate_input(manifest.actions[name], {"repo": "o/n", **arguments})


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("pr_edit", {"pr_number": 5, "title": ""}),
        ("pr_view", {"pr": "task/x"}),
        ("pr_reply", {"pr_number": 5, "body": "b", "comment_id": 9}),
        ("pr_close", {"pr_number": 5, "comment": "", "delete_branch": True}),
        ("job_log_url", {"job_id": 1}),
        *[("tag_list", {"prefix": prefix}) for prefix in ("", "v", "v0.", "release/1")],
        *[
            ("tag_create", {"tag": tag, "sha": SHA})
            for tag in ("v0.6.1", "release/1.0")
        ],
        ("run_rerun", {"run_id": 11}),
        ("run_rerun", {"run_id": 11, "failed_only": False}),
        ("run_rerun", {"run_id": 11, "failed_only": True}),
        ("pr_merge", {"pr_number": 31, "head_sha": SHA}),
        ("pr_merge", {"pr_number": 31.0, "head_sha": "f" * 40}),
    ],
)
def test_action_accepts_an_input_inside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """An empty field to edit, a branch as pr, and every optional member pass.

    A tag action accepts a prefix or a tag of letters, digits, and . _ / + -,
    and a sha of 40 lowercase hex digits.
    """
    validate_input(manifest.actions[name], {"repo": "o/n", **arguments})


@pytest.mark.parametrize("name", ["pr_create", "pr_edit"])
@pytest.mark.parametrize(
    "attach",
    [
        [],
        [{"path": "/r/x.png"}] * 51,
        [{"path": "r/x.png"}],
        [{"path": "/r/x#y.png"}],
        [{"path": "/r/x.png", "alt": "a#b"}],
        [{"path": "/r/x.png", "size": 1}],
        [{"alt": "a"}],
    ],
    ids=[
        "empty",
        "51-entries",
        "relative",
        "hash-in-path",
        "hash-in-alt",
        "unknown-member",
        "no-path",
    ],
)
def test_attach_refuses_an_entry_list_outside_its_schema(
    manifest: Manifest, name: str, attach: list[dict[str, object]]
) -> None:
    """No entry, 51, a relative path, a '#', a stray member, or no path fails."""
    arguments = {
        "pr_create": {"base": "main", "head": "task/x", "title": "t", "body": "b"},
        "pr_edit": {"pr_number": 5},
    }[name]

    with pytest.raises(InputError):
        validate_input(
            manifest.actions[name], {"repo": "o/n", **arguments, "attach": attach}
        )


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("pr_edit", {"pr_number": 5}),
        ("pr_create", {"base": "main", "head": "task/x", "title": "t", "body": "b"}),
    ],
)
def test_attach_accepts_fifty_entries_with_alt(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """Fifty absolute paths with alt pass, and attach alone is a pr_edit change."""
    attach = [{"path": f"/r/shot-{index}.png", "alt": "A shot"} for index in range(50)]

    validate_input(
        manifest.actions[name], {"repo": "o/n", **arguments, "attach": attach}
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"images": []},
        {"images": [{"path": "/r/x.png"}] * 51},
        {"images": [{"path": "r/x.png"}]},
        {"images": [{"path": "/r/x.png", "alt": "a"}]},
        {"images": [{}]},
        {"images": ["/r/x.png"]},
        {"images": [{"path": "/r/x.png"}], "pr_number": 5},
    ],
    ids=[
        "no-images",
        "empty",
        "51-images",
        "relative",
        "alt",
        "no-path",
        "bare-path",
        "unknown-member",
    ],
)
def test_image_upload_refuses_an_input_outside_its_schema(
    manifest: Manifest, arguments: dict[str, object]
) -> None:
    """No image, 51, a relative path, a member besides path, or a stray one fails."""
    with pytest.raises(InputError):
        validate_input(manifest.actions["image_upload"], {"repo": "o/n", **arguments})


def test_image_upload_accepts_fifty_images_and_a_hash_in_a_path(
    manifest: Manifest,
) -> None:
    """Fifty absolute paths pass, each with the '#' that attach refuses."""
    images = [{"path": f"/r/shot#{index}.png"} for index in range(50)]

    validate_input(manifest.actions["image_upload"], {"repo": "o/n", "images": images})


def test_dockerfile_links_each_script_action(manifest: Manifest) -> None:
    """The Dockerfile's /plugin/bin links, scripts.ACTIONS, and the manifest agree."""
    linked = LINKED_ACTIONS.search(DOCKERFILE_PATH.read_text())
    script_actions = {
        name
        for name, action in manifest.actions.items()
        if isinstance(action, ScriptAction)
    }

    assert linked is not None
    assert (set(linked[1].split()), set(scripts.ACTIONS)) == (
        script_actions,
        script_actions,
    )


def test_dockerfile_links_gh_cage_to_the_entry() -> None:
    """The image runs the wrapper under the name gh-cage, first on PATH."""
    assert GH_CAGE_LINK in DOCKERFILE_PATH.read_text()

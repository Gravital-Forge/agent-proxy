import re
from datetime import timedelta
from pathlib import Path

import pytest
from agent_proxy.config import EnvMount
from agent_proxy.plugins import Manifest, ScriptAction, parse_manifest
from agent_proxy.runner import InputError, validate_input
from neon_plugin import actions

PLUGIN_DIR = Path(__file__).parents[2]
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
DOCKERFILE_PATH = PLUGIN_DIR / "Dockerfile"
HCP_TERRAFORM_DOCKERFILE_PATH = PLUGIN_DIR.parent / "hcp-terraform" / "Dockerfile"
LINKED_ACTIONS = re.compile(r"for action in ([^;]+); do")
NEON_API_KEY = (EnvMount(env="NEON_API_KEY"),)
STRING = {"type": "string"}
NAME = "e2e-run-20261130t101500z-a1b2c3"
# Each action's timeout, input properties, required inputs, and data members.
ACTIONS: dict[
    str,
    tuple[
        timedelta, dict[str, dict[str, object]], set[str], dict[str, dict[str, object]]
    ],
] = {
    "branch_create": (
        timedelta(minutes=5),
        {},
        set(),
        {
            "branch": {
                "type": "object",
                "properties": {
                    "name": STRING,
                    "id": STRING,
                    "expires_at": STRING,
                    "env_file": STRING,
                },
                "required": ["name", "id", "expires_at", "env_file"],
                "additionalProperties": False,
            }
        },
    ),
    "branch_delete": (
        timedelta(minutes=2),
        {"name": {"type": "string", "maxLength": 100}},
        {"name"},
        {"name": STRING, "deleted": {"type": "boolean"}},
    ),
}


@pytest.fixture(scope="module")
def manifest() -> Manifest:
    """The plugin's manifest.json, parsed as the core parses describe's output."""
    return parse_manifest(MANIFEST_PATH.read_bytes())


def _script_action(manifest: Manifest, name: str) -> ScriptAction:
    action = manifest.actions[name]
    assert isinstance(action, ScriptAction)
    return action


def _output_schema(members: dict[str, dict[str, object]]) -> dict[str, object]:
    return {
        "type": "object",
        "properties": {
            "exit_code": {"type": "integer"},
            "stdout": STRING,
            "stderr": STRING,
            **members,
        },
        "required": ["exit_code", "stdout", "stderr"],
        "additionalProperties": False,
    }


def test_manifest_parses_with_no_warning(manifest: Manifest) -> None:
    """The core parses manifest.json and warns of nothing."""
    assert manifest.warnings() == ()


def test_manifest_declares_the_two_branch_actions(manifest: Manifest) -> None:
    """The manifest's actions are exactly the actions module's."""
    assert set(manifest.actions) == set(ACTIONS) == set(actions.ACTIONS)


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_script_action_runs_its_executable(manifest: Manifest, name: str) -> None:
    """Each action runs /plugin/bin/<name> with the key, its timeout, and schema."""
    timeout, _properties, _required, members = ACTIONS[name]
    action = _script_action(manifest, name)

    assert (
        action.executable,
        action.credentials,
        action.timeout,
        action.output_schema,
    ) == (f"/plugin/bin/{name}", NEON_API_KEY, timeout, _output_schema(members))


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_action_states_its_input(manifest: Manifest, name: str) -> None:
    """Each input_schema is a closed object with its properties and required ones."""
    _timeout, properties, required, _members = ACTIONS[name]
    schema = _script_action(manifest, name).input_schema

    assert schema == {
        "type": "object",
        "properties": properties,
        **({"required": sorted(required)} if required else {}),
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("branch_create", {"name": NAME}),
        ("branch_delete", {}),
        ("branch_delete", {"name": 7}),
        ("branch_delete", {"name": "x" * 101}),
        ("branch_delete", {"name": NAME, "id": "br-1"}),
    ],
)
def test_action_refuses_an_input_outside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """A stray, missing, mistyped, or overlong member fails."""
    with pytest.raises(InputError):
        validate_input(manifest.actions[name], arguments)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("branch_create", {}),
        ("branch_delete", {"name": NAME}),
        ("branch_delete", {"name": "x" * 100}),
    ],
)
def test_action_accepts_an_input_inside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """No input for a create, and a string of at most 100 for a delete, pass."""
    validate_input(manifest.actions[name], arguments)


def test_dockerfile_links_each_script_action(manifest: Manifest) -> None:
    """The Dockerfile's /plugin/bin links, ACTIONS, and the manifest agree."""
    linked = LINKED_ACTIONS.search(DOCKERFILE_PATH.read_text())

    assert linked is not None
    assert set(linked[1].split()) == set(actions.ACTIONS) == set(manifest.actions)


def test_dockerfile_starts_from_the_hcp_terraform_plugins_pinned_alpine() -> None:
    """The image's base is the same digest-pinned Alpine as hcp-terraform's."""
    assert (
        DOCKERFILE_PATH.read_text().splitlines()[0]
        == HCP_TERRAFORM_DOCKERFILE_PATH.read_text().splitlines()[0]
    )

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from agent_proxy.config import EnvMount
from agent_proxy.plugins import (
    Manifest,
    ScriptAction,
    parse_manifest,
    schema_validator,
)
from agent_proxy.runner import InputError, validate_input
from brightdata_plugin import actions, api

PLUGIN_DIR = Path(__file__).parents[2]
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
DOCKERFILE_PATH = PLUGIN_DIR / "Dockerfile"
NEON_DOCKERFILE_PATH = PLUGIN_DIR.parent / "neon" / "Dockerfile"
LINKED_ACTIONS = re.compile(r"for action in ([^;]+); do")
BRIGHTDATA_API_KEY = (EnvMount(env="BRIGHTDATA_API_KEY"),)
STRING = {"type": "string"}
PAGE = "https://example.com/docs"
# Each action's timeout, input properties, required inputs, and data members.
ACTIONS: dict[
    str,
    tuple[
        timedelta,
        dict[str, dict[str, object]],
        set[str],
        dict[str, dict[str, object]],
    ],
] = {
    "web_search": (
        timedelta(minutes=1),
        {
            "query": {"type": "string", "minLength": 1, "maxLength": 2048},
            "count": {"type": "integer", "minimum": 1, "maximum": 10},
            "country": {"type": "string", "pattern": "^[A-Za-z]{2}$"},
        },
        {"query"},
        {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"title": STRING, "url": STRING, "snippet": STRING},
                    "required": ["title", "url"],
                    "additionalProperties": False,
                },
            }
        },
    ),
    "web_fetch": (
        timedelta(minutes=3),
        {
            "url": {
                "type": "string",
                "pattern": "^https?://[^\\s]+$",
                "maxLength": 8192,
            },
            "render": {"type": "boolean"},
            "max_chars": {"type": "integer", "minimum": 1, "maximum": 10_485_760},
        },
        {"url"},
        {
            "url": STRING,
            "status_code": {"type": "integer"},
            "markdown": STRING,
            "markdown_truncated": {"type": "boolean"},
        },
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


def test_manifest_declares_the_two_actions(manifest: Manifest) -> None:
    """The manifest's actions are exactly the actions module's."""
    assert set(manifest.actions) == set(ACTIONS) == set(actions.ACTIONS)


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_script_action_runs_its_executable(manifest: Manifest, name: str) -> None:
    """Each action runs /plugin/bin/<name> with the key, its timeout, and its schema."""
    timeout, _properties, _required, members = ACTIONS[name]
    action = _script_action(manifest, name)

    assert (
        action.executable,
        action.credentials,
        action.timeout,
        action.output_schema,
    ) == (
        f"/plugin/bin/{name}",
        BRIGHTDATA_API_KEY,
        timeout,
        _output_schema(members),
    )


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_action_states_its_input(manifest: Manifest, name: str) -> None:
    """Each input_schema is a closed object with its properties and required ones."""
    _timeout, properties, required, _members = ACTIONS[name]
    schema = _script_action(manifest, name).input_schema

    assert schema == {
        "type": "object",
        "properties": properties,
        "required": sorted(required),
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("web_search", {}),
        ("web_search", {"query": ""}),
        ("web_search", {"query": "q" * 2049}),
        ("web_search", {"query": 5}),
        ("web_search", {"query": "q", "count": 0}),
        ("web_search", {"query": "q", "count": 11}),
        ("web_search", {"query": "q", "count": "5"}),
        ("web_search", {"query": "q", "count": 2.5}),
        ("web_search", {"query": "q", "country": "usa"}),
        ("web_search", {"query": "q", "country": "u"}),
        ("web_search", {"query": "q", "country": "u1"}),
        ("web_search", {"query": "q", "page": 2}),
        ("web_fetch", {}),
        ("web_fetch", {"url": ""}),
        ("web_fetch", {"url": "ftp://example.com/"}),
        ("web_fetch", {"url": "example.com"}),
        ("web_fetch", {"url": "https://exa mple.com/"}),
        ("web_fetch", {"url": "https://" + "x" * 8185}),
        ("web_fetch", {"url": PAGE, "render": "true"}),
        ("web_fetch", {"url": PAGE, "max_chars": 0}),
        ("web_fetch", {"url": PAGE, "max_chars": 10_485_761}),
        ("web_fetch", {"url": PAGE, "max_chars": "5"}),
        ("web_fetch", {"url": PAGE, "max_chars": 2.5}),
        ("web_fetch", {"url": PAGE, "format": "html"}),
        ("web_fetch", {"query": "q"}),
    ],
)
def test_action_refuses_an_input_outside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """A stray, missing, mistyped, overlong, or malformed member fails."""
    with pytest.raises(InputError):
        validate_input(manifest.actions[name], arguments)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("web_search", {"query": "q"}),
        ("web_search", {"query": "q" * 2048, "count": 10, "country": "Us"}),
        ("web_search", {"query": "é", "count": 1, "country": "ca"}),
        ("web_search", {"query": "q", "count": 5.0}),
        ("web_fetch", {"url": PAGE}),
        ("web_fetch", {"url": "http://x"}),
        ("web_fetch", {"url": "https://" + "x" * 8184, "render": True}),
        ("web_fetch", {"url": PAGE, "render": False, "max_chars": 1}),
        ("web_fetch", {"url": PAGE, "max_chars": 10_485_760}),
        ("web_fetch", {"url": PAGE, "max_chars": 5.0}),
    ],
)
def test_action_accepts_an_input_inside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """Values at each bound pass, and so does a float with no fraction."""
    validate_input(manifest.actions[name], arguments)


@pytest.mark.parametrize(
    ("name", "arguments", "body"),
    [
        (
            "web_search",
            {"query": "q"},
            b'{"organic":[{"title":"t","link":"https://e"}]}',
        ),
        ("web_search", {"query": "q"}, b"{}"),
        ("web_fetch", {"url": PAGE}, b"# Page"),
        ("web_fetch", {"url": PAGE, "max_chars": 2}, b"# Page"),
    ],
)
def test_a_success_result_validates_against_the_output_schema(
    manifest: Manifest,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    arguments: dict[str, object],
    body: bytes,
) -> None:
    """The core fails a script whose output its schema refuses, so a success passes."""
    monkeypatch.setattr(
        api,
        "request",
        lambda _body, *, deadline: api.Answer(status=200, body=body, cut=False),
    )
    monkeypatch.setenv("BRIGHTDATA_SERP_ZONE", "z")
    monkeypatch.setenv("BRIGHTDATA_UNLOCKER_ZONE", "z")
    result = actions.run_script(name, json.dumps(arguments).encode())

    assert result["exit_code"] == 0
    assert schema_validator(_script_action(manifest, name).output_schema).is_valid(
        result
    )


def test_a_cut_page_result_validates_against_the_output_schema(
    manifest: Manifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result marked markdown_truncated passes the schema."""
    monkeypatch.setattr(
        api,
        "request",
        lambda _body, *, deadline: api.Answer(status=404, body=b"x", cut=True),
    )
    monkeypatch.setenv("BRIGHTDATA_UNLOCKER_ZONE", "z")
    result = actions.run_script("web_fetch", json.dumps({"url": PAGE}).encode())

    assert result["markdown_truncated"] is True
    assert schema_validator(
        _script_action(manifest, "web_fetch").output_schema
    ).is_valid(result)


def test_dockerfile_links_each_script_action(manifest: Manifest) -> None:
    """The Dockerfile's /plugin/bin links, ACTIONS, and the manifest agree."""
    linked = LINKED_ACTIONS.search(DOCKERFILE_PATH.read_text())

    assert linked is not None
    assert set(linked[1].split()) == set(actions.ACTIONS) == set(manifest.actions)


def test_dockerfile_starts_from_the_neon_plugins_pinned_alpine() -> None:
    """The image's base is the same digest-pinned Alpine as the neon plugin's."""
    assert (
        DOCKERFILE_PATH.read_text().splitlines()[0]
        == NEON_DOCKERFILE_PATH.read_text().splitlines()[0]
    )

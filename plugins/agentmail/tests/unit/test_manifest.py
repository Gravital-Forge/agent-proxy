import re
from datetime import timedelta
from pathlib import Path

import pytest
from agent_proxy.config import EnvMount
from agent_proxy.plugins import Manifest, ScriptAction, parse_manifest
from agent_proxy.runner import InputError, validate_input
from agentmail_plugin import actions, settings

PLUGIN_DIR = Path(__file__).parents[2]
MANIFEST_PATH = PLUGIN_DIR / "manifest.json"
DOCKERFILE_PATH = PLUGIN_DIR / "Dockerfile"
NEON_DOCKERFILE_PATH = PLUGIN_DIR.parent / "neon" / "Dockerfile"
LINKED_ACTIONS = re.compile(r"for action in ([^;]+); do")
AGENTMAIL_API_KEY = (EnvMount(env="AGENTMAIL_API_KEY"),)
TIMEOUT = timedelta(minutes=1)
STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
ADDRESS = {"type": "string", "pattern": settings.ADDRESS_PATTERN, "maxLength": 254}
TEXT = {"type": "string", "minLength": 1, "maxLength": 100_000}
HTML = {"type": "string", "maxLength": 200_000}
ID = {"type": "string", "minLength": 1, "maxLength": 512}
PAGE_TOKEN = {"type": "string", "minLength": 1, "maxLength": 2048}
INBOX = "agent@agentmail.to"
TO = "operator@example.com"


def _limit(maximum: int) -> dict[str, object]:
    return {"type": "integer", "minimum": 1, "maximum": maximum}


def _addresses(min_items: int) -> dict[str, object]:
    return {
        "type": "array",
        "items": ADDRESS,
        **({"minItems": min_items} if min_items else {}),
        "maxItems": 50,
    }


def _records(members: dict[str, dict[str, object]], key: str) -> dict[str, object]:
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": members,
            "required": [key],
            "additionalProperties": False,
        },
    }


SENT = {"message_id": STRING, "thread_id": STRING}
# Each action's input properties, required inputs, and data members.
ACTIONS: dict[
    str,
    tuple[dict[str, dict[str, object]], set[str], dict[str, dict[str, object]]],
] = {
    "inbox_list": (
        {},
        set(),
        {
            "inboxes": _records(
                {"inbox_id": STRING, "email": STRING, "display_name": STRING},
                "inbox_id",
            )
        },
    ),
    "message_send": (
        {
            "inbox": ADDRESS,
            "to": _addresses(1),
            "cc": _addresses(0),
            "bcc": _addresses(0),
            "subject": {"type": "string", "maxLength": 998},
            "text": TEXT,
            "html": HTML,
        },
        {"inbox", "to", "subject", "text"},
        SENT,
    ),
    "message_reply": (
        {"inbox": ADDRESS, "message_id": ID, "text": TEXT, "html": HTML},
        {"inbox", "message_id", "text"},
        SENT,
    ),
    "thread_list": (
        {
            "inbox": ADDRESS,
            "limit": _limit(50),
            "page_token": PAGE_TOKEN,
            "labels": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                "maxItems": 20,
            },
        },
        {"inbox"},
        {
            "threads": _records(
                {
                    "thread_id": STRING,
                    "subject": STRING,
                    "preview": STRING,
                    "last_message_id": STRING,
                    "timestamp": STRING,
                    "senders": STRINGS,
                    "recipients": STRINGS,
                    "labels": STRINGS,
                    "message_count": {"type": "integer"},
                },
                "thread_id",
            ),
            "next_page_token": STRING,
        },
    ),
    "thread_get": (
        {
            "inbox": ADDRESS,
            "thread_id": ID,
            "limit": _limit(20),
            "page_token": PAGE_TOKEN,
        },
        {"inbox", "thread_id"},
        {
            "thread_id": STRING,
            "subject": STRING,
            "messages": _records(
                {
                    "message_id": STRING,
                    "from": STRING,
                    "subject": STRING,
                    "timestamp": STRING,
                    "text": STRING,
                    "extracted_text": STRING,
                    "to": STRINGS,
                    "cc": STRINGS,
                    "labels": STRINGS,
                    "truncated": {"type": "boolean"},
                },
                "message_id",
            ),
            "next_page_token": STRING,
        },
    ),
}
SEND = {"inbox": INBOX, "to": [TO], "subject": "Hi", "text": "Hello"}
REPLY = {"inbox": INBOX, "message_id": "<m-1@example.test>", "text": "Thanks"}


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


def test_manifest_declares_the_five_actions(manifest: Manifest) -> None:
    """The manifest's actions are exactly the actions module's."""
    assert set(manifest.actions) == set(ACTIONS) == set(actions.ACTIONS)


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_script_action_runs_its_executable(manifest: Manifest, name: str) -> None:
    """Each action runs /plugin/bin/<name> with the key, a minute, and its schema."""
    _properties, _required, members = ACTIONS[name]
    action = _script_action(manifest, name)

    assert (
        action.executable,
        action.credentials,
        action.timeout,
        action.output_schema,
    ) == (f"/plugin/bin/{name}", AGENTMAIL_API_KEY, TIMEOUT, _output_schema(members))


@pytest.mark.parametrize("name", sorted(ACTIONS))
def test_action_states_its_input(manifest: Manifest, name: str) -> None:
    """Each input_schema is a closed object with its properties and required ones."""
    properties, required, _members = ACTIONS[name]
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
        ("inbox_list", {"inbox": INBOX}),
        ("message_send", {**SEND, "to": ["Operator <operator@example.com>"]}),
        ("message_send", {**SEND, "to": ["operator@example.com, x@example.com"]}),
        ("message_send", {**SEND, "to": ["operator@localhost"]}),
        ("message_send", {**SEND, "to": ["operator@@example.com"]}),
        ("message_send", {**SEND, "to": [f"{'o' * 243}@example.com"]}),
        ("message_send", {**SEND, "to": []}),
        ("message_send", {**SEND, "to": [TO] * 51}),
        ("message_send", {**SEND, "cc": [TO] * 51}),
        ("message_send", {**SEND, "bcc": ["Name <x@example.com>"]}),
        ("message_send", {**SEND, "inbox": "agent"}),
        ("message_send", {**SEND, "subject": "s" * 999}),
        ("message_send", {**SEND, "text": ""}),
        ("message_send", {**SEND, "text": "t" * 100_001}),
        ("message_send", {**SEND, "html": "h" * 200_001}),
        ("message_send", {**SEND, "reply_to": [TO]}),
        ("message_send", {"inbox": INBOX, "to": [TO], "text": "Hello"}),
        ("message_reply", {**REPLY, "message_id": ""}),
        ("message_reply", {**REPLY, "message_id": "m" * 513}),
        ("message_reply", {**REPLY, "to": [TO]}),
        ("message_reply", {**REPLY, "reply_all": True}),
        ("message_reply", {"inbox": INBOX, "text": "Thanks"}),
        ("thread_list", {}),
        ("thread_list", {"inbox": INBOX, "limit": 0}),
        ("thread_list", {"inbox": INBOX, "limit": 51}),
        ("thread_list", {"inbox": INBOX, "limit": "5"}),
        ("thread_list", {"inbox": INBOX, "page_token": ""}),
        ("thread_list", {"inbox": INBOX, "labels": [""]}),
        ("thread_list", {"inbox": INBOX, "labels": ["l"] * 21}),
        ("thread_get", {"inbox": INBOX}),
        ("thread_get", {"inbox": INBOX, "thread_id": ""}),
        ("thread_get", {"inbox": INBOX, "thread_id": "thd-1", "limit": 21}),
        ("thread_get", {"inbox": INBOX, "thread_id": "thd-1", "labels": ["l"]}),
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
        ("inbox_list", {}),
        ("message_send", SEND),
        ("message_send", {**SEND, "subject": "", "text": "t" * 100_000}),
        ("message_send", {**SEND, "to": ["O'Brien+mail@Sub.Example-Mail.com"] * 50}),
        ("message_send", {**SEND, "to": [f"{'o' * 242}@example.com"]}),
        ("message_send", {**SEND, "cc": [], "bcc": [TO], "html": "h" * 200_000}),
        ("message_reply", REPLY),
        ("message_reply", {**REPLY, "message_id": "m" * 512, "html": "<p>x</p>"}),
        ("thread_list", {"inbox": INBOX}),
        (
            "thread_list",
            {"inbox": INBOX, "limit": 50, "page_token": "p", "labels": ["l"] * 20},
        ),
        ("thread_get", {"inbox": INBOX, "thread_id": "thd-1"}),
        (
            "thread_get",
            {"inbox": INBOX, "thread_id": "thd-1", "limit": 20, "page_token": "p"},
        ),
    ],
)
def test_action_accepts_an_input_inside_its_schema(
    manifest: Manifest, name: str, arguments: dict[str, object]
) -> None:
    """Bare addresses, and values at each bound, pass."""
    validate_input(manifest.actions[name], arguments)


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

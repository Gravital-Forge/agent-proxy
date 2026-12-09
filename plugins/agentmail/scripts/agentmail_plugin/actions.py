"""The five script actions, and run_script, which turns their errors into results.

A reply reads the original message first and names its recipients in to,
because AgentMail does not say whom a reply with no to reaches, nor whether a
to replaces that default or adds to it.
"""

import json
import os
from collections.abc import Callable, Mapping
from email.utils import getaddresses
from typing import Literal, NotRequired, TypedDict

from agentmail_plugin import api, settings
from agentmail_plugin.errors import ApiError, RefusalError
from agentmail_plugin.settings import Settings

REFUSAL_EXIT = 2
FAILURE_EXIT = 1
REFUSAL_PREFIX = "agentmail plugin refused: "
DEADLINE_SECONDS = 45
INBOX_PAGE_LIMIT = 100
INBOX_PAGES = 20
THREAD_LIST_LIMIT = 20
THREAD_GET_LIMIT = 10
TEXT_CHARACTERS = 8000
# The core caps a script's stdout at 256 KiB; this leaves the rest as margin.
OUTPUT_BUDGET_BYTES = 200_000


def _is_string(value: object) -> bool:
    return isinstance(value, str)


def _is_strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


type Member = Callable[[object], bool]

INBOX_MEMBERS: Mapping[str, Member] = {
    "inbox_id": _is_string,
    "email": _is_string,
    "display_name": _is_string,
}
THREAD_MEMBERS: Mapping[str, Member] = {
    "thread_id": _is_string,
    "subject": _is_string,
    "preview": _is_string,
    "last_message_id": _is_string,
    "timestamp": _is_string,
    "senders": _is_strings,
    "recipients": _is_strings,
    "labels": _is_strings,
    "message_count": _is_count,
}
MESSAGE_MEMBERS: Mapping[str, Member] = {
    "message_id": _is_string,
    "from": _is_string,
    "subject": _is_string,
    "timestamp": _is_string,
    "text": _is_string,
    "extracted_text": _is_string,
    "to": _is_strings,
    "cc": _is_strings,
    "labels": _is_strings,
}
CUT_MEMBERS = ("text", "extracted_text")


class SendInput(TypedDict):
    inbox: str
    to: list[str]
    cc: NotRequired[list[str]]
    bcc: NotRequired[list[str]]
    subject: str
    text: str
    html: NotRequired[str]


class ReplyInput(TypedDict):
    inbox: str
    message_id: str
    text: str
    html: NotRequired[str]


class ThreadListInput(TypedDict):
    inbox: str
    limit: NotRequired[int]
    page_token: NotRequired[str]
    labels: NotRequired[list[str]]


class ThreadGetInput(TypedDict):
    inbox: str
    thread_id: str
    limit: NotRequired[int]
    page_token: NotRequired[str]


def inbox_list(arguments: Mapping[str, object], grant: Settings) -> dict[str, object]:
    """Return the inboxes the key reaches that the grant names.

    Raises:
        ApiError: a page failed, or answered inboxes that are not a list.
    """
    deadline = _deadline()
    found: list[dict[str, object]] = []
    query: dict[str, api.QueryValue] = {"limit": INBOX_PAGE_LIMIT}
    for _page in range(INBOX_PAGES):
        answer = api.request("GET", "/inboxes", deadline=deadline, query=query)
        listed = _records("GET /inboxes", answer, "inboxes", INBOX_MEMBERS, "inbox_id")
        found += [inbox for inbox in listed if _granted(grant, inbox)]
        token = answer.get("next_page_token")
        if not isinstance(token, str) or _found_every_inbox(grant, found):
            break
        query = {"limit": INBOX_PAGE_LIMIT, "page_token": token}
    return {"inboxes": found}


def _granted(grant: Settings, inbox: Mapping[str, object]) -> bool:
    """Return whether the inbox's id or email is one the grant names."""
    return any(grant.has_inbox(name) for name in _names(inbox))


def _found_every_inbox(grant: Settings, found: list[dict[str, object]]) -> bool:
    """Return whether found holds, by id or email, every inbox the grant names."""
    named = {name.lower() for inbox in found for name in _names(inbox)}
    return grant.inboxes <= named


def _names(inbox: Mapping[str, object]) -> list[str]:
    """Return the inbox's id, and its email when it has one."""
    return [
        name
        for name in (inbox["inbox_id"], inbox.get("email"))
        if isinstance(name, str)
    ]


def message_send(arguments: SendInput, grant: Settings) -> dict[str, object]:
    """Send a message from the inbox, and return its message_id and thread_id.

    Raises:
        RefusalError: the inbox, or an address of to, cc, or bcc, is outside
            the grant.
        ApiError: the send failed, or answered without an id.
    """
    inbox = arguments["inbox"]
    grant.check_inbox(inbox)
    for address in [
        *arguments["to"],
        *arguments.get("cc", []),
        *arguments.get("bcc", []),
    ]:
        grant.check_recipient(address)
    body: dict[str, object] = {
        "to": arguments["to"],
        "subject": arguments["subject"],
        "text": arguments["text"],
    }
    for optional in ("cc", "bcc", "html"):
        if optional in arguments:
            body[optional] = arguments[optional]
    path = f"/inboxes/{api.path_segment(inbox)}/messages/send"
    answer = api.request("POST", path, deadline=_deadline(), body=body)
    return _sent(f"POST {path}", answer)


def message_reply(arguments: ReplyInput, grant: Settings) -> dict[str, object]:
    """Reply to a message whose senders the grant names, and return the reply's ids.

    Raises:
        RefusalError: the inbox is outside the grant, the id cannot be a path
            segment, or the original's from or a reply_to address is outside
            the grant or is not one address.
        ApiError: the read or the reply failed, the original holds no from or
            a malformed reply_to, or the reply answered without an id.
    """
    deadline = _deadline()
    inbox = arguments["inbox"]
    grant.check_inbox(inbox)
    path = (
        f"/inboxes/{api.path_segment(inbox)}"
        f"/messages/{api.path_segment(arguments['message_id'])}"
    )
    original = api.request("GET", path, deadline=deadline)
    body: dict[str, object] = {
        "to": _reply_recipients(f"GET {path}", original, grant),
        "text": arguments["text"],
    }
    if "html" in arguments:
        body["html"] = arguments["html"]
    reply_path = f"{path}/reply"
    answer = api.request("POST", reply_path, deadline=deadline, body=body)
    return _sent(f"POST {reply_path}", answer)


def _reply_recipients(
    label: str, original: Mapping[str, object], grant: Settings
) -> list[str]:
    """Return the original's reply_to addresses, or else its from address.

    Raises:
        RefusalError: the from or a reply_to address is not one address, or
            is outside the grant.
        ApiError: from is not a string, or reply_to is not a list of strings.
    """
    sender = original.get("from")
    if not isinstance(sender, str):
        raise ApiError(f"{label} answered no from")
    reply_to = original.get("reply_to")
    if reply_to is None:
        reply_to = []
    if not _is_strings(reply_to):
        raise ApiError(f"{label} answered a reply_to that is not a list of strings")
    from_address = _checked_address(grant, "from", sender)
    reply_addresses = [_checked_address(grant, "reply_to", value) for value in reply_to]
    return reply_addresses or [from_address]


def _checked_address(
    grant: Settings, member: Literal["from", "reply_to"], value: str
) -> str:
    """Return the one bare address value holds, once the grant admits it.

    Raises:
        RefusalError: value is not one address, or the address is outside
            the grant.
    """
    pairs = getaddresses([value])
    if len(pairs) != 1 or not settings.is_address(pairs[0][1]):
        raise RefusalError(
            f"the original message's {member} '{value}' is not one address the "
            "plugin can check"
        )
    address = pairs[0][1]
    grant.check_recipient(address)
    return address


def _sent(label: str, answer: Mapping[str, object]) -> dict[str, object]:
    """Return the message_id and thread_id a send or a reply answered.

    Raises:
        ApiError: either is not a string.
    """
    sent: dict[str, object] = {}
    for key in ("message_id", "thread_id"):
        value = answer.get(key)
        if not isinstance(value, str):
            raise ApiError(f"{label} answered no {key}")
        sent[key] = value
    return sent


def thread_list(arguments: ThreadListInput, grant: Settings) -> dict[str, object]:
    """Return a page of the inbox's threads, and the token of the next page.

    Raises:
        RefusalError: the inbox is outside the grant.
        ApiError: the list failed, or answered threads that are not a list.
    """
    inbox = arguments["inbox"]
    grant.check_inbox(inbox)
    query: dict[str, api.QueryValue] = {
        "limit": arguments.get("limit", THREAD_LIST_LIMIT)
    }
    for optional in ("page_token", "labels"):
        if optional in arguments:
            query[optional] = arguments[optional]
    path = f"/inboxes/{api.path_segment(inbox)}/threads"
    answer = api.request("GET", path, deadline=_deadline(), query=query)
    threads = _records(f"GET {path}", answer, "threads", THREAD_MEMBERS, "thread_id")
    return {"threads": threads, **_copied(answer, {"next_page_token": _is_string})}


def thread_get(arguments: ThreadGetInput, grant: Settings) -> dict[str, object]:
    """Return a thread with a page of its messages, each message's text cut.

    Raises:
        RefusalError: the inbox is outside the grant, or the thread id cannot
            be a path segment.
        ApiError: the read failed, or answered messages that are not a list.
    """
    inbox = arguments["inbox"]
    thread_id = arguments["thread_id"]
    grant.check_inbox(inbox)
    query: dict[str, api.QueryValue] = {
        "limit": arguments.get("limit", THREAD_GET_LIMIT)
    }
    if "page_token" in arguments:
        query["page_token"] = arguments["page_token"]
    path = f"/inboxes/{api.path_segment(inbox)}/threads/{api.path_segment(thread_id)}"
    answer = api.request("GET", path, deadline=_deadline(), query=query)
    messages = _records(
        f"GET {path}", answer, "messages", MESSAGE_MEMBERS, "message_id"
    )
    return {
        "thread_id": thread_id,
        **_copied(answer, {"subject": _is_string}),
        "messages": [_cut(message) for message in messages],
        **_copied(answer, {"next_page_token": _is_string}),
    }


def _cut(message: dict[str, object]) -> dict[str, object]:
    """Return message with each text member cut to TEXT_CHARACTERS, marked if cut."""
    cut = dict(message)
    for key in CUT_MEMBERS:
        text = message.get(key)
        if isinstance(text, str) and len(text) > TEXT_CHARACTERS:
            cut[key] = text[:TEXT_CHARACTERS]
            cut["truncated"] = True
    return cut


def _records(
    label: str,
    answer: Mapping[str, object],
    key: str,
    members: Mapping[str, Member],
    identifier: str,
) -> list[dict[str, object]]:
    """Return the entries of answer's list key, each holding only its typed members.

    An entry is kept only when it is an object whose identifier member is of
    its type.

    Raises:
        ApiError: answer's key is not a list.
    """
    entries = answer.get(key)
    if not isinstance(entries, list):
        raise ApiError(f"{label} answered {key} that are not a list")
    copies = [_copied(entry, members) for entry in entries if isinstance(entry, dict)]
    return [copy for copy in copies if identifier in copy]


def _copied(
    source: Mapping[str, object], members: Mapping[str, Member]
) -> dict[str, object]:
    """Return the members of source whose values are of their stated types."""
    return {
        key: source[key]
        for key, is_typed in members.items()
        if key in source and is_typed(source[key])
    }


def _deadline() -> float:
    """Return the deadline of an action that starts now."""
    return api.clock() + DEADLINE_SECONDS


ACTIONS: Mapping[str, Callable[..., dict[str, object]]] = {
    "inbox_list": inbox_list,
    "message_send": message_send,
    "message_reply": message_reply,
    "thread_list": thread_list,
    "thread_get": thread_get,
}


def run_script(name: str, stdin: bytes) -> dict[str, object]:
    """Run the script action name on the JSON input stdin holds, and return its result.

    A refusal is exit code 2, and a failed request exit code 1, each with no
    stdout and its reason on stderr. A success is exit code 0 with the
    action's data members, unless its encoding passes OUTPUT_BUDGET_BYTES,
    which is a failure.
    """
    arguments = json.loads(stdin)
    try:
        grant = settings.load(os.environ)
        data = ACTIONS[name](arguments, grant)
    except RefusalError as refusal:
        return _result(REFUSAL_EXIT, f"{REFUSAL_PREFIX}{refusal}\n")
    except ApiError as failure:
        return _result(FAILURE_EXIT, f"{failure}\n")
    success = {**_result(0, ""), **data}
    size = len(json.dumps(success, separators=(",", ":")).encode())
    if size > OUTPUT_BUDGET_BYTES:
        return _result(
            FAILURE_EXIT,
            f"the result is {size} bytes, over the plugin's budget of "
            f"{OUTPUT_BUDGET_BYTES}; ask for a smaller limit\n",
        )
    return success


def _result(exit_code: int, stderr: str) -> dict[str, object]:
    """Return a result with exit_code, no stdout, and stderr."""
    return {"exit_code": exit_code, "stdout": "", "stderr": stderr}

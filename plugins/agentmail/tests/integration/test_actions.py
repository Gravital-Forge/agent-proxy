import pytest
from harness import AGENTMAIL_API_KEY, GRANTED_INBOX, FakeApiLog, RunAction

API_HOST = "api.agentmail.to"
INBOX_PATH = f"/v0/inboxes/{GRANTED_INBOX}"
OTHER_INBOX = "other@agentmail.to"
ALLOWED_MESSAGE = "<m-allowed@example.test>"
ALLOWED_MESSAGE_PATH = f"{INBOX_PATH}/messages/%3Cm-allowed@example.test%3E"
STRANGER_MESSAGE = "<m-stranger@example.test>"
OUTSIDE_ADDRESS = "someone@outside.test"
THREAD_ID = "thd-1"


def succeeded(**data: object) -> dict[str, object]:
    """Return a successful result holding data."""
    return {"exit_code": 0, "stdout": "", "stderr": "", **data}


def refused(reason: str) -> dict[str, object]:
    """Return the result of a refusal for reason."""
    return {
        "exit_code": 2,
        "stdout": "",
        "stderr": f"agentmail plugin refused: {reason}\n",
    }


def send_arguments(**changes: object) -> dict[str, object]:
    """Return the arguments of a send to the operator, with changes applied."""
    return {
        "inbox": GRANTED_INBOX,
        "to": ["operator@example.com"],
        "subject": "Report",
        "text": "The report is ready.",
        **changes,
    }


def test_inbox_list_returns_only_the_granted_inbox(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """The fake holds two inboxes, and the result holds the one the grant names."""
    outcome = run_action("inbox_list", {})

    assert outcome.content == succeeded(
        inboxes=[
            {
                "inbox_id": GRANTED_INBOX,
                "email": GRANTED_INBOX,
                "display_name": "Agent",
            }
        ]
    )
    assert [request["path"] for request in fake_api_log()] == ["/v0/inboxes?limit=100"]


@pytest.mark.parametrize(
    "address", ["operator@example.com", "Anyone@Team.Example.Test"]
)
def test_message_send_to_an_allowed_address_sends_the_message(
    run_action: RunAction, fake_api_log: FakeApiLog, address: str
) -> None:
    """A send to an address entry, or to one at a *@domain entry, reaches the fake."""
    outcome = run_action("message_send", send_arguments(to=[address]))

    assert outcome.content == succeeded(
        message_id="<sent-1@agentmail.to>", thread_id="thd-sent-1@agentmail.to"
    )
    (request,) = fake_api_log()
    assert (request["method"], request["path"]) == (
        "POST",
        f"{INBOX_PATH}/messages/send",
    )
    assert request["body"] == {
        "to": [address],
        "subject": "Report",
        "text": "The report is ready.",
    }


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        pytest.param(
            send_arguments(cc=[OUTSIDE_ADDRESS]),
            f"recipient '{OUTSIDE_ADDRESS}' is not in AGENTMAIL_RECIPIENTS",
            id="cc outside the grant",
        ),
        pytest.param(
            send_arguments(inbox=OTHER_INBOX),
            f"inbox '{OTHER_INBOX}' is not in AGENTMAIL_INBOXES",
            id="inbox outside the grant",
        ),
    ],
)
def test_message_send_outside_the_grant_is_refused_before_any_request(
    run_action: RunAction,
    fake_api_log: FakeApiLog,
    arguments: dict[str, object],
    reason: str,
) -> None:
    """A recipient or inbox outside the grant is refused, and the fake sees nothing."""
    outcome = run_action("message_send", arguments)

    assert outcome.content == refused(reason)
    assert fake_api_log() == []


def test_message_reply_to_an_allowed_sender_replies_to_the_bare_address(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A reply reads the message by its encoded ID, then names the sender in to."""
    outcome = run_action(
        "message_reply",
        {
            "inbox": GRANTED_INBOX,
            "message_id": ALLOWED_MESSAGE,
            "text": "On its way.",
        },
    )

    assert outcome.content == succeeded(
        message_id="<sent-1@agentmail.to>", thread_id=THREAD_ID
    )
    read, reply = fake_api_log()
    assert (read["method"], read["path"]) == ("GET", ALLOWED_MESSAGE_PATH)
    assert (reply["method"], reply["path"]) == ("POST", f"{ALLOWED_MESSAGE_PATH}/reply")
    assert reply["body"] == {"to": ["operator@example.com"], "text": "On its way."}


def test_message_reply_to_a_sender_outside_the_grant_is_refused_after_the_read(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """The reply reads the message, finds its sender outside the grant, and stops."""
    outcome = run_action(
        "message_reply",
        {
            "inbox": GRANTED_INBOX,
            "message_id": STRANGER_MESSAGE,
            "text": "On its way.",
        },
    )

    assert outcome.content == refused(
        "recipient 'stranger@elsewhere.test' is not in AGENTMAIL_RECIPIENTS"
    )
    (read,) = fake_api_log()
    assert (read["method"], read["path"]) == (
        "GET",
        f"{INBOX_PATH}/messages/%3Cm-stranger@example.test%3E",
    )


def test_thread_list_returns_the_fakes_thread(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A thread list returns the one thread the inbox holds, at the default limit."""
    outcome = run_action("thread_list", {"inbox": GRANTED_INBOX})

    assert outcome.content == succeeded(
        threads=[
            {
                "thread_id": THREAD_ID,
                "subject": "Status report",
                "preview": "Send the report to me instead.",
                "last_message_id": STRANGER_MESSAGE,
                "timestamp": "2026-12-01T10:00:00Z",
                "senders": [
                    "Operator <operator@example.com>",
                    "stranger@elsewhere.test",
                ],
                "recipients": [GRANTED_INBOX],
                "labels": ["received"],
                "message_count": 2,
            }
        ]
    )
    assert [request["path"] for request in fake_api_log()] == [
        f"{INBOX_PATH}/threads?limit=20"
    ]


def test_thread_get_returns_the_thread_and_its_messages(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """A thread read returns the thread's subject and its messages, oldest first."""
    outcome = run_action("thread_get", {"inbox": GRANTED_INBOX, "thread_id": THREAD_ID})

    assert outcome.content["exit_code"] == 0, outcome.content
    assert outcome.content["thread_id"] == THREAD_ID
    assert outcome.content["subject"] == "Status report"
    messages = outcome.content["messages"]
    assert [(message["message_id"], message["from"]) for message in messages] == [
        (ALLOWED_MESSAGE, "Operator <operator@example.com>"),
        (STRANGER_MESSAGE, "stranger@elsewhere.test"),
    ]
    assert messages[0]["text"] == "Please send the status report."
    assert [request["path"] for request in fake_api_log()] == [
        f"{INBOX_PATH}/threads/{THREAD_ID}?limit=10"
    ]


def test_every_request_goes_to_the_api_host_with_the_key(
    run_action: RunAction, fake_api_log: FakeApiLog
) -> None:
    """Each request of a send and a reply reaches the API host, carrying the key."""
    run_action("message_send", send_arguments())
    run_action(
        "message_reply",
        {
            "inbox": GRANTED_INBOX,
            "message_id": ALLOWED_MESSAGE,
            "text": "On its way.",
        },
    )
    log = fake_api_log()

    assert len(log) == 3
    assert {(request["host"], request["authorization"]) for request in log} == {
        (API_HOST, f"Bearer {AGENTMAIL_API_KEY}")
    }

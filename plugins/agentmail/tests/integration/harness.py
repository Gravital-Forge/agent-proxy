"""What the agentmail plugin's integration tests share with their fixtures."""

from collections.abc import Callable, Mapping
from typing import Protocol

from agent_proxy.runner import Outcome

AGENTMAIL_API_KEY = "test-agentmail-api-key"
GRANTED_INBOX = "agent@agentmail.to"
GRANT_ENV = {
    "AGENTMAIL_INBOXES": GRANTED_INBOX,
    "AGENTMAIL_RECIPIENTS": "operator@example.com,*@team.example.test",
}

type FakeApiLog = Callable[[], list[dict[str, object]]]


class RunAction(Protocol):
    def __call__(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        env: Mapping[str, str] = GRANT_ENV,
    ) -> Outcome:
        """Run the named action in a cage against the fake.

        The cage is granted agentmail-api-key as AGENTMAIL_API_KEY, env, and
        the one read-only root the root fixture names.
        """

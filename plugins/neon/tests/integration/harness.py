"""What the neon plugin's integration tests share with their fixtures."""

from collections.abc import Callable, Mapping
from typing import Protocol

from agent_proxy.runner import Outcome

NEON_API_KEY = "test-neon-api-key"
GRANT_ENV = {
    "NEON_PROJECT_ID": "example-project-123456",
    "NEON_PARENT_BRANCH_ID": "br-main-123456",
    "NEON_BRANCH_PREFIX": "run",
    "NEON_BRANCH_TTL_MINUTES": "120",
    "NEON_ROLE_NAME": "app_user",
    "NEON_DATABASE_NAME": "appdb",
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

        The cage is granted neon-api-key as NEON_API_KEY, env, and the one
        rw root the root fixture names.
        """

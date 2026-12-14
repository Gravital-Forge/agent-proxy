"""What the brightdata plugin's integration tests share with their fixtures."""

from collections.abc import Callable, Mapping
from typing import Protocol

from agent_proxy.runner import Outcome

BRIGHTDATA_API_KEY = "test-brightdata-api-key"
SERP_ZONE = "test_serp"
UNLOCKER_ZONE = "test_unlocker"
GRANT_ENV = {
    "BRIGHTDATA_SERP_ZONE": SERP_ZONE,
    "BRIGHTDATA_UNLOCKER_ZONE": UNLOCKER_ZONE,
}

type FakeApiLog = Callable[[], list[dict[str, object]]]


class RunAction(Protocol):
    def __call__(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        env: Mapping[str, str] = GRANT_ENV,
        key: str = BRIGHTDATA_API_KEY,
    ) -> Outcome:
        """Run the named action in a cage against the fake.

        The cage is granted brightdata-api-key, holding key, as
        BRIGHTDATA_API_KEY, env, and the one read-only root the root fixture
        names.
        """

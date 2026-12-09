"""The script actions, and run_script, which turns their errors into results."""

import json
import os
from collections.abc import Callable, Mapping

from agentmail_plugin import settings
from agentmail_plugin.errors import ApiError, RefusalError
from agentmail_plugin.settings import Settings

REFUSAL_EXIT = 2
FAILURE_EXIT = 1
REFUSAL_PREFIX = "agentmail plugin refused: "

ACTIONS: Mapping[
    str, Callable[[Mapping[str, object], Settings], dict[str, object]]
] = {}


def run_script(name: str, stdin: bytes) -> dict[str, object]:
    """Run the script action name on the JSON input stdin holds, and return its result.

    A refusal is exit code 2, and a failed request exit code 1, each with no
    stdout and its reason on stderr. A success is exit code 0 with the
    action's data members.
    """
    arguments = json.loads(stdin)
    try:
        grant = settings.load(os.environ)
        data = ACTIONS[name](arguments, grant)
    except RefusalError as refusal:
        return _result(REFUSAL_EXIT, f"{REFUSAL_PREFIX}{refusal}\n")
    except ApiError as failure:
        return _result(FAILURE_EXIT, f"{failure}\n")
    return {**_result(0, ""), **data}


def _result(exit_code: int, stderr: str) -> dict[str, object]:
    """Return a result with exit_code, no stdout, and stderr."""
    return {"exit_code": exit_code, "stdout": "", "stderr": stderr}

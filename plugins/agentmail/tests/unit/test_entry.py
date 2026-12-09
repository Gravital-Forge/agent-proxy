import io
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from agentmail_plugin import actions, entry
from agentmail_plugin.errors import ApiError, RefusalError
from agentmail_plugin.settings import Settings

ENTRY = Path(__file__).parents[2] / "scripts" / "entry"
REFUSED_LINE = (
    json.dumps(
        {
            "exit_code": 2,
            "stdout": "",
            "stderr": (
                "agentmail plugin refused: AGENTMAIL_INBOXES is not set or names "
                "no inbox; the grant's env sets it\n"
            ),
        },
        separators=(",", ":"),
    )
    + "\n"
)


@pytest.fixture(autouse=True)
def _no_inboxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset the inboxes, so every action refuses before any request."""
    monkeypatch.delenv("AGENTMAIL_INBOXES", raising=False)


@pytest.mark.parametrize(
    "name",
    ["inbox_list", "message_send", "message_reply", "thread_list", "thread_get"],
)
def test_main_sends_a_script_name_to_its_action(
    name: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The main function prints the action's result on its stdin input as one line."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))

    exit_code = entry.main([f"/plugin/bin/{name}"])

    assert (exit_code, capsys.readouterr().out) == (0, REFUSED_LINE)


def test_a_script_link_prints_its_result_as_compact_json(tmp_path: Path) -> None:
    """A link named for a script action, run as a program, prints one JSON line."""
    link = tmp_path / "bin" / "thread_get"
    link.parent.mkdir()
    link.symlink_to(ENTRY)

    completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [sys.executable, str(link)],
        capture_output=True,
        check=False,
        input='{"inbox":"agent@agentmail.to","thread_id":"thd-1"}',
        text=True,
    )

    assert (completed.returncode, completed.stdout) == (0, REFUSED_LINE)


def test_main_refuses_a_name_with_no_action(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name that no script action runs under is refused with exit 2."""
    exit_code = entry.main(["/plugin/bin/message_burn"])

    assert exit_code == 2
    assert capsys.readouterr().err == (
        "agentmail plugin refused: no action is named 'message_burn'\n"
    )


def test_a_link_with_no_action_refuses_when_run_as_a_program(tmp_path: Path) -> None:
    """A link named for no script action, run as a program, exits 2."""
    link = tmp_path / "bin" / "message_burn"
    link.parent.mkdir()
    link.symlink_to(ENTRY)

    completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [sys.executable, str(link)],
        capture_output=True,
        check=False,
        input="{}",
        text=True,
    )

    assert completed.returncode == 2
    assert completed.stderr == (
        "agentmail plugin refused: no action is named 'message_burn'\n"
    )


@pytest.mark.parametrize(
    ("error", "exit_code", "stderr"),
    [
        (RefusalError("no way"), 2, "agentmail plugin refused: no way\n"),
        (ApiError("GET /x answered 500: no"), 1, "GET /x answered 500: no\n"),
    ],
)
def test_run_script_turns_an_action_error_into_a_result(
    monkeypatch: pytest.MonkeyPatch, error: Exception, exit_code: int, stderr: str
) -> None:
    """A refusal is exit 2 and a failed request exit 1, each with no stdout."""

    def failing(arguments: Mapping[str, object], grant: Settings) -> dict[str, object]:
        raise error

    monkeypatch.setitem(actions.ACTIONS, "failing_action", failing)
    monkeypatch.setenv("AGENTMAIL_INBOXES", "agent@agentmail.to")
    monkeypatch.setenv("AGENTMAIL_RECIPIENTS", "operator@example.com")

    assert actions.run_script("failing_action", b"{}") == {
        "exit_code": exit_code,
        "stdout": "",
        "stderr": stderr,
    }

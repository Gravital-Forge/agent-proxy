import io
import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest
from agent_proxy.results import OUTPUT_CAP_BYTES
from brightdata_plugin import actions, api, entry
from brightdata_plugin.errors import ApiError, RefusalError

ENTRY = Path(__file__).parents[2] / "scripts" / "entry"
SEARCH_INPUT = '{"query":"agent proxy"}'
FETCH_INPUT = '{"url":"https://example.com/"}'
ASTRAL = "\U0001f600"
LARGEST_SAFE_MAX_CHARS = 13_650
LONGEST_URL = "http://" + ASTRAL * 8185


def _refused_line(zone: str) -> str:
    return (
        json.dumps(
            {
                "exit_code": 2,
                "stdout": "",
                "stderr": (
                    f"brightdata plugin refused: {zone} is not set; "
                    "the grant's env sets it\n"
                ),
            },
            separators=(",", ":"),
        )
        + "\n"
    )


SEARCH_REFUSED_LINE = _refused_line("BRIGHTDATA_SERP_ZONE")
FETCH_REFUSED_LINE = _refused_line("BRIGHTDATA_UNLOCKER_ZONE")


@pytest.fixture(autouse=True)
def _no_zones(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset both zones, so every action refuses before any request."""
    monkeypatch.delenv("BRIGHTDATA_SERP_ZONE", raising=False)
    monkeypatch.delenv("BRIGHTDATA_UNLOCKER_ZONE", raising=False)


@pytest.mark.parametrize(
    ("name", "stdin", "line"),
    [
        ("web_search", SEARCH_INPUT, SEARCH_REFUSED_LINE),
        ("web_fetch", FETCH_INPUT, FETCH_REFUSED_LINE),
    ],
)
def test_main_sends_a_script_name_to_its_action(
    name: str,
    stdin: str,
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The main function prints the action's result on its stdin input as one line."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode())))

    exit_code = entry.main([f"/plugin/bin/{name}"])

    assert (exit_code, capsys.readouterr().out) == (0, line)


def test_a_script_link_prints_its_result_as_compact_json(tmp_path: Path) -> None:
    """A link named for a script action, run as a program, prints one JSON line."""
    link = tmp_path / "bin" / "web_fetch"
    link.parent.mkdir()
    link.symlink_to(ENTRY)

    completed = subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [sys.executable, str(link)],
        capture_output=True,
        check=False,
        input=FETCH_INPUT,
        text=True,
    )

    assert (completed.returncode, completed.stdout) == (0, FETCH_REFUSED_LINE)


def test_main_refuses_a_name_with_no_action(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A name that no script action runs under is refused with exit 2."""
    exit_code = entry.main(["/plugin/bin/web_burn"])

    assert exit_code == 2
    assert capsys.readouterr().err == (
        "brightdata plugin refused: no action is named 'web_burn'\n"
    )


def test_a_link_with_no_action_refuses_when_run_as_a_program(tmp_path: Path) -> None:
    """A link named for no script action, run as a program, exits 2."""
    link = tmp_path / "bin" / "web_burn"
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
        "brightdata plugin refused: no action is named 'web_burn'\n"
    )


@pytest.mark.parametrize(
    ("error", "exit_code", "stderr"),
    [
        (RefusalError("no way"), 2, "brightdata plugin refused: no way\n"),
        (
            ApiError("POST /request answered 500: no"),
            1,
            "POST /request answered 500: no\n",
        ),
    ],
)
def test_run_script_turns_an_action_error_into_a_result(
    monkeypatch: pytest.MonkeyPatch, error: Exception, exit_code: int, stderr: str
) -> None:
    """A refusal is exit 2 and a failed request exit 1, each with no stdout."""

    def failing(
        arguments: Mapping[str, object], environ: Mapping[str, str]
    ) -> dict[str, object]:
        raise error

    monkeypatch.setitem(actions.ACTIONS, "failing_action", failing)

    assert actions.run_script("failing_action", b"{}") == {
        "exit_code": exit_code,
        "stdout": "",
        "stderr": stderr,
    }


def test_run_script_hands_the_action_the_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The action reads the grant's settings from os.environ."""
    seen: list[Mapping[str, str]] = []

    def recording(
        arguments: Mapping[str, object], environ: Mapping[str, str]
    ) -> dict[str, object]:
        seen.append(environ)
        return {}

    monkeypatch.setitem(actions.ACTIONS, "recording_action", recording)
    monkeypatch.setenv("BRIGHTDATA_SERP_ZONE", "z")

    actions.run_script("recording_action", b"{}")

    assert seen[0]["BRIGHTDATA_SERP_ZONE"] == "z"


def _printed_worst_case_fetch(
    max_chars: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> str:
    """Return what the entry prints for the largest result max_chars allows.

    The page is one astral character longer than max_chars, so max_chars cuts
    it and the result carries markdown_truncated, and the target's status has
    three digits. Each astral character, in the url and in the markdown, is a
    12-byte surrogate pair once json.dumps escapes it.
    """
    answer = api.Answer(status=599, body=(ASTRAL * (max_chars + 1)).encode(), cut=False)
    monkeypatch.setattr(api, "request", lambda body, *, deadline: answer)
    monkeypatch.setenv("BRIGHTDATA_UNLOCKER_ZONE", "z")
    stdin = json.dumps({"url": LONGEST_URL, "max_chars": max_chars}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    assert entry.main(["/plugin/bin/web_fetch"]) == 0
    printed = capsys.readouterr().out
    assert printed.isascii()
    assert printed.endswith(',"markdown_truncated":true}\n')
    return printed


def test_the_largest_safe_max_chars_keeps_a_result_under_the_core_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The README's max_chars keeps the worst-case printed result within the cap.

    The core counts the bytes of stdout, the newline of print included.
    """
    printed = _printed_worst_case_fetch(LARGEST_SAFE_MAX_CHARS, monkeypatch, capsys)

    assert len(LONGEST_URL) == 8192
    assert len(printed) <= OUTPUT_CAP_BYTES


def test_one_more_character_than_the_largest_safe_max_chars_passes_the_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The figure is the largest: one more astral character passes the cap."""
    printed = _printed_worst_case_fetch(LARGEST_SAFE_MAX_CHARS + 1, monkeypatch, capsys)

    assert len(printed) > OUTPUT_CAP_BYTES

from collections.abc import Mapping


class FakeGit:
    """A git stand-in that answers each argument list with canned output."""

    def __init__(self, answers: Mapping[tuple[str, ...], str | Exception]) -> None:
        """Answer each argument tuple in answers with its output or its exception."""
        self._answers = dict(answers)

    def __call__(self, *args: str) -> str:
        """Return the canned output for args, raise its exception, or fail the test."""
        if args not in self._answers:
            raise AssertionError(f"unexpected git call: {args!r}")
        answer = self._answers[args]
        if isinstance(answer, Exception):
            raise answer
        return answer

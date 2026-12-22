import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from release_tools.check_pr import Failed, Passed, check_pr
from release_tools.errors import ReleaseError
from release_tools.git import repository
from release_tools.notes import release_notes


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Exit 2 with one line on stderr, in place of argparse's usage block."""
        self.exit(2, f"{self.prog}: error: {message}\n")


def _label_set(value: str) -> frozenset[str]:
    return frozenset(filter(None, (label.strip() for label in value.split(","))))


def _check_pr(args: argparse.Namespace) -> int:
    verdict = check_pr(repository(args.repo_root), args.base, args.head, args.labels)
    match verdict:
        case Passed(reason):
            print(f"ok: {reason}")
            return 0
        case Failed(errors):
            for error in errors:
                print(error, file=sys.stderr)
            return 1


def _notes(args: argparse.Namespace) -> int:
    git = repository(args.repo_root)
    print(release_notes(git, args.tag, args.main, args.repo_url))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="release_tools")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check-pr", help="judge one pull request")
    check.add_argument("--repo-root", type=Path, required=True)
    check.add_argument("--base", required=True, help="the base commit's SHA")
    check.add_argument("--head", required=True, help="the head commit's SHA")
    check.add_argument(
        "--labels",
        type=_label_set,
        required=True,
        help="the pull request's labels, comma-separated",
    )
    check.set_defaults(run=_check_pr)

    notes = commands.add_parser(
        "notes", help="check a release tag and print its release notes"
    )
    notes.add_argument("--repo-root", type=Path, required=True)
    notes.add_argument("--tag", required=True, help="the vX.Y.Z tag to release")
    notes.add_argument(
        "--main", required=True, help="the ref the tag's commit must be on"
    )
    notes.add_argument(
        "--repo-url", required=True, help="the repository's URL, for relative links"
    )
    notes.set_defaults(run=_notes)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the release_tools command argv names, and return its exit status."""
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except ReleaseError as error:
        print(error, file=sys.stderr)
        return 1

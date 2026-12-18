import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from release_tools.assemble import assemble
from release_tools.changelog import CHANGELOG, entry_body, rewrite_links
from release_tools.check_pr import Failed, Passed, check_pr
from release_tools.errors import ReleaseError
from release_tools.git import repository
from release_tools.publish_plan import Publish, Skip, publish_plan
from release_tools.version import Version, parse_version


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """Exit 2 with one line on stderr, in place of argparse's usage block."""
        self.exit(2, f"{self.prog}: error: {message}\n")


def _label_set(value: str) -> frozenset[str]:
    return frozenset(filter(None, (label.strip() for label in value.split(","))))


def _version(value: str) -> Version:
    try:
        return parse_version(value)
    except ReleaseError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise ReleaseError(f"{path}: {error.strerror or error}") from None
    except UnicodeDecodeError:
        raise ReleaseError(f"{path}: the file is not UTF-8") from None


def _check_pr(args: argparse.Namespace) -> int:
    verdict = check_pr(
        repository(args.repo_root), args.base, args.head, args.branch, args.labels
    )
    match verdict:
        case Passed(reason):
            print(f"ok: {reason}")
            return 0
        case Failed(errors):
            for error in errors:
                print(error, file=sys.stderr)
            return 1


def _assemble(args: argparse.Namespace) -> int:
    version = assemble(repository(args.repo_root), args.repo_root, args.from_ref)
    print("nothing to release" if version is None else f"assembled {version.tag}")
    return 0


def _publish_plan(args: argparse.Namespace) -> int:
    releases = {line.strip() for line in _read_text(args.releases).splitlines()}
    match publish_plan(repository(args.repo_root), args.ref, releases - {""}):
        case Skip(version):
            print(f"skip {version.tag}")
        case Publish(version, target):
            print(f"publish {version} {target}")
    return 0


def _notes(args: argparse.Namespace) -> int:
    changelog = _read_text(args.repo_root / CHANGELOG)
    body = entry_body(changelog, args.version)
    print(rewrite_links(body, args.version, args.repo_url))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="release_tools")
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check-pr", help="judge one pull request")
    check.add_argument("--repo-root", type=Path, required=True)
    check.add_argument("--base", required=True, help="the base commit's SHA")
    check.add_argument("--head", required=True, help="the head commit's SHA")
    check.add_argument("--branch", required=True, help="the head branch's name")
    check.add_argument(
        "--labels",
        type=_label_set,
        required=True,
        help="the pull request's labels, comma-separated",
    )
    check.set_defaults(run=_check_pr)

    assembly = commands.add_parser(
        "assemble", help="write the next release into the working tree"
    )
    assembly.add_argument("--repo-root", type=Path, required=True)
    assembly.add_argument(
        "--from-ref",
        default="HEAD",
        help="the ref every input is read from (default: HEAD)",
    )
    assembly.set_defaults(run=_assemble)

    plan = commands.add_parser(
        "publish-plan", help="decide what the publish workflow does"
    )
    plan.add_argument("--repo-root", type=Path, required=True)
    plan.add_argument("--ref", required=True, help="the commit CI passed on main")
    plan.add_argument(
        "--releases",
        type=Path,
        required=True,
        help="a file with each existing release's tag name, one per line",
    )
    plan.set_defaults(run=_publish_plan)

    notes = commands.add_parser("notes", help="print one version's release notes")
    notes.add_argument("--repo-root", type=Path, required=True)
    notes.add_argument("--version", type=_version, required=True, help="X.Y.Z")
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

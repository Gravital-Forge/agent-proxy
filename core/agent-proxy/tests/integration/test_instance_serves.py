"""The instance, started on the agent's own daemon, serves both plugins."""

import contextlib
import json
import os
import secrets
import socket
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import docker.errors
import pytest
import yaml
from conftest import TEST_LABELS
from docker import DockerClient
from docker.models.containers import Container
from instance_harness import (
    call_tool,
    docker_exec,
    exec_ok,
    free_port,
    list_tools,
    read_audit_lines,
    removed_on_exit,
    run_start_script,
    tool_content,
    tool_refusal,
    wait_for_mcp,
)

from agent_proxy import egress
from agent_proxy.credentials import unset_message
from agent_proxy.mcp import REFUSAL_PREFIX
from agent_proxy.selfcheck import SELF_CHECK_TOOL

EXAMPLE_CONFIG = Path(__file__).parents[4] / "examples" / "instance.yaml"
EXAMPLE_TREE = "/home/agent-01/Projects"
UNTRACKED_FILE = "untracked.txt"
PROBE_GRANT = {
    "roots": [],
    "domains": [],
    "credentials": {"probe-secret": {"file": "/run/credentials/probe"}},
}
GIT_IDENTITY = (
    "-c",
    "user.name=apx-it",
    "-c",
    "user.email=apx-it@example.invalid",
    "-c",
    "commit.gpgsign=false",
)
STAT_SCRIPT = "import os, sys; s = os.stat(sys.argv[1]); print(s.st_dev, s.st_ino)"
UNBUILT_PLUGINS = frozenset({"hcp-terraform", "github-app"})
CREDENTIAL_TOOLS = {
    "github_pr_view": "github-token",
    "probe_read_credential": "probe-secret",
}
WARNING_LINES = tuple(
    f"agent-proxy: warning: {unset_message(credential)}"
    for credential in CREDENTIAL_TOOLS.values()
)
PR_VIEW_ARGUMENTS = {"repo": "example-org/n", "pr": "77"}
CHECK_DOMAIN = "api.github.com"
ABSENT_ROOT = "absent"
CHECK_HEADER = "SCOPE\tCHECK\tSUBJECT\tRESULT\tDETAIL"
PULL_SCOPE = "pull"
LEFT_CAGE_LABELS = {"agent-proxy.cage": "1", **TEST_LABELS}
LEFT_CAGE_SECONDS = "300"
TEST_NET_ADDRESS = "192.0.2.1"


@dataclass(frozen=True)
class _Tree:
    agent_tree: Path
    repo: Path
    state_dir: Path
    config_dir: Path


def _git(repo: Path, *arguments: str) -> None:
    subprocess.run(  # noqa: S603 - the test passes its own arguments
        ["git", "-C", str(repo), *arguments],  # noqa: S607 - the git CLI on PATH
        capture_output=True,
        check=True,
    )


def _make_tree(tmp_path: Path) -> _Tree:
    """Make the agent tree with its fixture repository, and the instance's directories.

    The state directory stays one short name under tmp_path: the control
    socket inside it must fit the Unix socket path limit.
    """
    projects = tmp_path / "Projects"
    projects.mkdir()
    agent_tree = projects.resolve(strict=True)
    (agent_tree / ".agent-proxy-overflow").mkdir()
    repo = agent_tree / "example-repo"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    (repo / "README").write_text("fixture\n", encoding="utf-8")
    _git(repo, "add", "README")
    _git(repo, *GIT_IDENTITY, "commit", "--quiet", "--message", "init")
    (repo / UNTRACKED_FILE).write_text("untracked\n", encoding="utf-8")
    state_dir = tmp_path / "s"
    state_dir.mkdir()
    config_dir = tmp_path / "c"
    config_dir.mkdir()
    return _Tree(
        agent_tree=agent_tree,
        repo=repo,
        state_dir=state_dir.resolve(strict=True),
        config_dir=config_dir.resolve(strict=True),
    )


def _full_config(
    agent_tree: Path, git_plugin: str, github_plugin: str, probe_plugin: str
) -> dict[str, object]:
    """Return the sample config for agent_tree, with the pushed plugins and a probe.

    The config leaves out the hcp-terraform and github-app plugins, because
    the test builds no image for either. So it also leaves out every grant of
    their actions, and the provided credentials, which github-app provides,
    with every grant that names one.
    """
    text = EXAMPLE_CONFIG.read_text(encoding="utf-8")
    config = yaml.safe_load(text.replace(EXAMPLE_TREE, str(agent_tree)))
    for plugin in UNBUILT_PLUGINS:
        del config["plugins"][plugin]
    provided = config.pop("provided_credentials")
    for scope in config["scopes"].values():
        scope["grants"] = {
            action: grant
            for action, grant in scope["grants"].items()
            if action.split(".", 1)[0] not in UNBUILT_PLUGINS
            and provided.keys().isdisjoint(grant["credentials"])
        }
    config["plugins"]["git"] = git_plugin
    config["plugins"]["github"] = github_plugin
    config["plugins"]["probe"] = probe_plugin
    config["scopes"]["probe"] = {"grants": {"probe.read_credential": PROBE_GRANT}}
    return config


def _write_yaml(path: Path, document: dict[str, object]) -> None:
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _assert_warns_unset_credentials(output: str) -> None:
    lines = output.splitlines()
    for warning in WARNING_LINES:
        assert warning in lines, output


def _mint(name: str, scope: str) -> str:
    """Mint a token for scope, which must exit 0 and warn of each unset credential."""
    minted = docker_exec(
        name, ["agent-proxy", "token", "mint", "--name", scope, "--scope", scope]
    )
    assert minted.returncode == 0, minted.stderr
    _assert_warns_unset_credentials(minted.stderr)
    return minted.stdout.strip()


def _assert_owned_with_mode(path: Path, mode: int) -> None:
    status = path.stat()
    assert status.st_uid == os.getuid(), path
    assert stat.S_IMODE(status.st_mode) == mode, (path, oct(status.st_mode))


def test_the_instance_serves_both_plugins_on_the_agents_daemon(
    docker_client: DockerClient,
    labelled_instance_image: str,
    git_plugin: str,
    github_stub_plugin: str,
    pinned_plugin: str,
    tmp_path: Path,
) -> None:
    """Start with no credential stored, get refused, store them, then call each tool.

    The steps follow the deployment guide's first start, so their order matters: no
    reload comes between storing the credentials and the calls that use them.
    """
    tree = _make_tree(tmp_path)
    full = _full_config(tree.agent_tree, git_plugin, github_stub_plugin, pinned_plugin)
    _write_yaml(tree.config_dir / "config.yaml", full)
    name = f"apx-it-serves-{secrets.token_hex(4)}"
    port = free_port()
    github_token = f"gh-{secrets.token_hex(8)}"
    probe_secret = f"probe-{secrets.token_hex(8)}"

    with removed_on_exit(docker_client, name):
        started = run_start_script(
            (
                labelled_instance_image,
                name,
                str(port),
                str(tree.config_dir),
                str(tree.state_dir),
                str(tree.agent_tree),
            )
        )
        assert started.returncode == 0, started.stderr
        url = wait_for_mcp(docker_client, name, port)
        _assert_warns_unset_credentials(
            docker_client.containers.get(name).logs().decode()
        )

        reloaded = docker_exec(name, ["agent-proxy", "reload"])
        assert reloaded.returncode == 0, reloaded.stderr
        assert reloaded.stdout == "reloaded\n"
        _assert_warns_unset_credentials(reloaded.stderr)

        dev_token = _mint(name, "dev-agent")
        probe_token = _mint(name, "probe")
        assert "github_pr_view" in list_tools(url, dev_token)
        assert "probe_read_credential" in list_tools(url, probe_token)

        for tool, token, arguments in (
            ("github_pr_view", dev_token, PR_VIEW_ARGUMENTS),
            ("probe_read_credential", probe_token, {}),
        ):
            refusal = tool_refusal(call_tool(url, token, tool, arguments))
            assert refusal == REFUSAL_PREFIX + unset_message(CREDENTIAL_TOOLS[tool])

        for credential, value in (
            ("github-token", github_token),
            ("probe-secret", probe_secret),
        ):
            exec_ok(name, ["agent-proxy", "credential", "set", credential], value)

        repo_arguments = {"repo": str(tree.repo)}
        status = tool_content(call_tool(url, dev_token, "git_status", repo_arguments))
        assert status["exit_code"] == 0
        assert UNTRACKED_FILE in status["stdout"]
        host_stat = tree.repo.stat()
        seen = exec_ok(name, ["python", "-c", STAT_SCRIPT, str(tree.repo)]).split()
        assert seen == [str(host_stat.st_dev), str(host_stat.st_ino)]

        viewed = tool_content(
            call_tool(url, dev_token, "github_pr_view", PR_VIEW_ARGUMENTS)
        )
        assert json.loads(viewed["stdout"])["gh_token"] == github_token

        read = tool_content(call_tool(url, probe_token, "probe_read_credential", {}))
        assert read["stdout"] == probe_secret

        audit_lines = read_audit_lines(name)
        refusals = [
            [line["refusal"] for line in audit_lines if line["action"] == tool]
            for tool in ("git_status", *CREDENTIAL_TOOLS)
        ]
        assert refusals == [
            [None],
            [unset_message("github-token"), None],
            [unset_message("probe-secret"), None],
        ], audit_lines

        proxy_name = egress.network_name(egress.list_key(["api.github.com"]))
        proxy = docker_client.containers.get(proxy_name)
        assert proxy.status == "running"
        assert proxy.labels["agent-proxy.test"] == "1"
        assert egress._READY_MESSAGE.encode() in proxy.logs()
        proxy_config = tree.state_dir / "egress" / proxy_name / "proxy.yaml"
        credential_file = tree.state_dir / "credentials" / "probe-secret"
        for path in (proxy_config, credential_file):
            _assert_owned_with_mode(path, 0o600)
            _assert_owned_with_mode(path.parent, 0o700)


def _check_config(tree: _Tree, probe_plugin: str) -> dict[str, object]:
    """Return a config whose one scope, check, fails its credential and one root."""
    grant = {
        "roots": [
            {"path": str(tree.repo), "mode": "rw"},
            {"path": str(tree.agent_tree / ABSENT_ROOT), "mode": "ro"},
        ],
        "domains": [CHECK_DOMAIN],
        "credentials": {"probe-secret": {"file": "/run/credentials/probe"}},
    }
    return {
        "agent_tree": str(tree.agent_tree),
        "overflow_dir": str(tree.agent_tree / ".agent-proxy-overflow"),
        "max_cages": 4,
        "plugins": {"probe": probe_plugin},
        "scopes": {"check": {"grants": {"probe.read_credential": grant}}},
    }


def _triples(report: dict[str, object]) -> list[tuple[object, object, object]]:
    return [
        (entry["check"], entry["subject"], entry["ok"]) for entry in report["checks"]
    ]


def _rows(report: dict[str, object]) -> str:
    """Return the command's stdout for report: the header, then one row per entry."""
    rows = [CHECK_HEADER]
    for entry in report["checks"]:
        result = "pass" if entry["ok"] else "fail"
        fields = (report["scope"], entry["check"], entry["subject"], result)
        rows.append("\t".join((*fields, entry["detail"])))
    return "".join(f"{row}\n" for row in rows)


def test_the_self_check_reports_each_kind_through_both_entrances(
    docker_client: DockerClient,
    labelled_instance_image: str,
    pinned_plugin: str,
    tmp_path: Path,
) -> None:
    """Fail each kind of check once on purpose, through the tool and the command.

    The first round fails the unstored credential and the absent root. The
    second stores the credential, stops the egress proxy, and removes the
    plugin image the instance pulled at start.
    """
    tree = _make_tree(tmp_path)
    _write_yaml(tree.config_dir / "config.yaml", _check_config(tree, pinned_plugin))
    name = f"apx-it-check-{secrets.token_hex(4)}"
    port = free_port()
    probe_secret = f"probe-{secrets.token_hex(8)}"
    proxy_name = egress.network_name(egress.list_key([CHECK_DOMAIN]))
    repo, absent = str(tree.repo), str(tree.agent_tree / ABSENT_ROOT)
    overflow_dir = str(tree.agent_tree / ".agent-proxy-overflow")

    with removed_on_exit(docker_client, name):
        started = run_start_script(
            (
                labelled_instance_image,
                name,
                str(port),
                str(tree.config_dir),
                str(tree.state_dir),
                str(tree.agent_tree),
            )
        )
        assert started.returncode == 0, started.stderr
        url = wait_for_mcp(docker_client, name, port)

        mint = ["agent-proxy", "token", "mint", "--name", "check", "--scope", "check"]
        token = exec_ok(name, mint).strip()
        assert list_tools(url, token) == [SELF_CHECK_TOOL, "probe_read_credential"]

        first = tool_content(call_tool(url, token, SELF_CHECK_TOOL, {}))
        assert first["ok"] is False
        assert first["scope"] == "check"
        assert _triples(first) == [
            ("credential", "probe-secret", False),
            ("root", repo, True),
            ("root", absent, False),
            ("overflow_dir", overflow_dir, True),
            ("egress", proxy_name, True),
            ("plugin", "probe", True),
        ]
        assert first["checks"][0]["detail"] == unset_message("probe-secret")

        checked = docker_exec(name, ["agent-proxy", "check"])
        assert checked.returncode == 1, checked.stderr
        assert checked.stdout == _rows(first)
        assert "agent-proxy: 2 of 6 checks failed" in checked.stderr.splitlines()

        exec_ok(
            name, ["agent-proxy", "credential", "set", "probe-secret"], probe_secret
        )
        docker_client.containers.get(proxy_name).stop()
        docker_client.images.remove(
            docker_client.images.get(pinned_plugin).id, force=True
        )
        with pytest.raises(docker.errors.ImageNotFound):
            docker_client.images.get(pinned_plugin)

        second = tool_content(call_tool(url, token, SELF_CHECK_TOOL, {}))
        assert second["ok"] is False
        assert _triples(second) == [
            ("credential", "probe-secret", True),
            ("root", repo, True),
            ("root", absent, False),
            ("overflow_dir", overflow_dir, True),
            ("egress", proxy_name, False),
            ("plugin", "probe", False),
        ]

        scoped = docker_exec(name, ["agent-proxy", "check", "--scope", "check"])
        assert scoped.returncode == 1, scoped.stderr
        assert scoped.stdout == _rows(second)
        assert "agent-proxy: 3 of 6 checks failed" in scoped.stderr.splitlines()

        refused = docker_exec(name, ["agent-proxy", "check", "--scope", "nope"])
        assert refused.returncode == 1
        assert refused.stdout == ""
        assert "'nope'" in refused.stderr

        audit_lines = read_audit_lines(name)
        assert len(audit_lines) == 4, audit_lines
        assert all(line["action"] == SELF_CHECK_TOOL for line in audit_lines)
        assert all(line["refusal"] is None for line in audit_lines)
        token_names = [line["token_name"] for line in audit_lines]
        assert token_names == ["check", None, "check", None]
        seen = (
            json.dumps(audit_lines),
            json.dumps([first, second]),
            checked.stdout + checked.stderr,
            scoped.stdout + scoped.stderr,
            refused.stdout + refused.stderr,
        )
        assert all(probe_secret not in text for text in seen)


def test_an_instance_pulls_its_verifier_by_digest_at_start(
    docker_client: DockerClient,
    labelled_instance_image: str,
    pinned_plugin: str,
    pinned_verifier: str,
    tmp_path: Path,
) -> None:
    """A verifier the daemon lacks, named by digest, is pulled, and a cage mounts it."""
    tree = _make_tree(tmp_path)
    config = {
        "agent_tree": str(tree.agent_tree),
        "overflow_dir": str(tree.agent_tree / ".agent-proxy-overflow"),
        "max_cages": 1,
        "plugins": {"probe": pinned_plugin},
        "scopes": {
            PULL_SCOPE: {
                "grants": {
                    "probe.echo": {"roots": [], "domains": [], "credentials": {}}
                }
            }
        },
    }
    _write_yaml(tree.config_dir / "config.yaml", config)
    name = f"apx-it-verifier-{secrets.token_hex(4)}"
    port = free_port()

    with removed_on_exit(docker_client, name):
        started = run_start_script(
            (
                labelled_instance_image,
                name,
                str(port),
                str(tree.config_dir),
                str(tree.state_dir),
                str(tree.agent_tree),
                "--env",
                f"AGENT_PROXY_VERIFIER_IMAGE={pinned_verifier}",
            )
        )
        assert started.returncode == 0, started.stderr
        url = wait_for_mcp(docker_client, name, port)
        mint = ["agent-proxy", "token", "mint", "--name", PULL_SCOPE]
        token = exec_ok(name, [*mint, "--scope", PULL_SCOPE]).strip()

        echoed = tool_content(call_tool(url, token, "probe_echo", {"text": "pulled"}))

        assert echoed["exit_code"] == 0
        assert echoed["stdout"] == "pulled\n"
        docker_client.images.get(pinned_verifier)


def _gone(client: DockerClient, container: Container) -> bool:
    try:
        client.containers.get(container.id)
    except docker.errors.NotFound:
        return True
    return False


def _removal_line(container: Container) -> str:
    return f"agent-proxy: removed the left cage {container.name!r}"


def test_an_instance_removes_the_cages_left_on_its_daemon_before_it_serves(
    docker_client: DockerClient,
    labelled_instance_image: str,
    runner_image: str,
    tmp_path: Path,
) -> None:
    """A running and a stopped cage are gone once it serves; an unlabelled one stays.

    The bystander carries the test label but no cage label, so only the cage
    label sets the left cages apart from it. The instance's log holds one
    removal line for each left cage, and none for the bystander.
    """
    tree = _make_tree(tmp_path)
    config = {
        "agent_tree": str(tree.agent_tree),
        "overflow_dir": str(tree.agent_tree / ".agent-proxy-overflow"),
        "max_cages": 1,
        "plugins": {},
        "scopes": {"empty": {"grants": {}}},
    }
    _write_yaml(tree.config_dir / "config.yaml", config)
    name = f"apx-it-sweep-{secrets.token_hex(4)}"
    port = free_port()
    sleep = ["sleep", LEFT_CAGE_SECONDS]
    running = docker_client.containers.run(
        runner_image, sleep, detach=True, labels=LEFT_CAGE_LABELS
    )
    stopped = docker_client.containers.run(
        runner_image, ["true"], detach=True, labels=LEFT_CAGE_LABELS
    )
    bystander = docker_client.containers.run(
        runner_image, sleep, detach=True, labels=TEST_LABELS
    )

    try:
        assert stopped.wait()["StatusCode"] == 0
        running.reload()
        assert running.status == "running"
        with removed_on_exit(docker_client, name):
            started = run_start_script(
                (
                    labelled_instance_image,
                    name,
                    str(port),
                    str(tree.config_dir),
                    str(tree.state_dir),
                    str(tree.agent_tree),
                )
            )
            assert started.returncode == 0, started.stderr
            wait_for_mcp(docker_client, name, port)
            log = docker_client.containers.get(name).logs().decode()

            assert _gone(docker_client, running)
            assert _gone(docker_client, stopped)
            assert not _gone(docker_client, bystander)
            lines = log.splitlines()
            assert lines.count(_removal_line(running)) == 1, log
            assert lines.count(_removal_line(stopped)) == 1, log
            assert _removal_line(bystander) not in lines, log
    finally:
        for container in (running, stopped, bystander):
            with contextlib.suppress(docker.errors.NotFound):
                container.remove(force=True)


def _primary_ipv4_address() -> str | None:
    """Return the host's primary non-loopback IPv4 address, or None without one.

    Connecting a UDP socket sends no packet; it only makes the kernel pick the
    local address that routes to the TEST-NET-1 address.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((TEST_NET_ADDRESS, 9))
        except OSError:
            return None
        address = probe.getsockname()[0]
    return None if address.startswith("127.") else address


def test_an_instance_started_with_bind_serves_at_that_address(
    docker_client: DockerClient,
    labelled_instance_image: str,
    pinned_plugin: str,
    tmp_path: Path,
) -> None:
    """--bind publishes the instance on the host's address, and list_tools answers."""
    address = _primary_ipv4_address()
    if address is None:
        pytest.fail(
            "inconclusive: the host has no non-loopback IPv4 address, so there "
            "is no address to bind the instance on"
        )
    tree = _make_tree(tmp_path)
    config = {
        "agent_tree": str(tree.agent_tree),
        "overflow_dir": str(tree.agent_tree / ".agent-proxy-overflow"),
        "max_cages": 1,
        "plugins": {"probe": pinned_plugin},
        "scopes": {
            PULL_SCOPE: {
                "grants": {
                    "probe.echo": {"roots": [], "domains": [], "credentials": {}}
                }
            }
        },
    }
    _write_yaml(tree.config_dir / "config.yaml", config)
    name = f"apx-it-bind-{secrets.token_hex(4)}"
    port = free_port()

    with removed_on_exit(docker_client, name):
        started = run_start_script(
            (
                "--bind",
                address,
                labelled_instance_image,
                name,
                str(port),
                str(tree.config_dir),
                str(tree.state_dir),
                str(tree.agent_tree),
            )
        )
        assert started.returncode == 0, started.stderr
        url = wait_for_mcp(docker_client, name, port, address)
        mint = ["agent-proxy", "token", "mint", "--name", PULL_SCOPE]
        token = exec_ok(name, [*mint, "--scope", PULL_SCOPE]).strip()

        assert list_tools(url, token) == sorted([SELF_CHECK_TOOL, "probe_echo"])

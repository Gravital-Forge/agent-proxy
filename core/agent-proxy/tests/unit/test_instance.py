import json
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import docker.errors
import pytest
import yaml
from egress_fakes import RecordingEgress

from agent_proxy import runner
from agent_proxy.audit import AuditWriter, tail
from agent_proxy.config import ConfigError, load_config
from agent_proxy.credentials import unset_message
from agent_proxy.mcp import Instance
from agent_proxy.plugins import CommandAction, Manifest, PluginImageError
from agent_proxy.reload import (
    CONTROL_SOCKET_NAME,
    ControlError,
    Snapshot,
    request_check,
    request_reload,
)
from agent_proxy.selfcheck import SELF_CHECK_TOOL
from agent_proxy.uploads import UploadStore

SWEEPER_THREAD = "overflow-sweeper"
UPLOAD_SWEEPER_THREAD = "upload-sweeper"
GITHUB_IMAGE = "ghcr.io/example/github@sha256:" + "c" * 64
PINNED_VERIFIER = "ghcr.io/example/agent-proxy-verifier@sha256:" + "d" * 64
CONFIG = {
    "agent_tree": "/srv/agents/alpha",
    "overflow_dir": "/srv/agents/alpha/overflow",
    "max_cages": 4,
    "plugins": {},
    "scopes": {"ci": {"grants": {}}},
}
PR_VIEW = Manifest(
    actions={
        "pr_view": CommandAction(
            name="pr_view",
            input_schema={"type": "object", "additionalProperties": False},
            credentials=(),
            timeout=timedelta(seconds=30),
            argv=("gh", "pr", "view"),
            parameters=(),
            passthrough_args=False,
        )
    }
)
UNSTORED_TOKEN_CONFIG = CONFIG | {
    "plugins": {"github": GITHUB_IMAGE},
    "scopes": {
        "ci": {
            "grants": {
                "github.pr_view": {
                    "roots": [],
                    "domains": [],
                    "credentials": {"github-token": {"env": "GH_TOKEN"}},
                }
            }
        }
    },
}


@pytest.fixture
def state_dir() -> Iterator[Path]:
    """A state directory under /tmp, since an AF_UNIX path caps at 107 bytes."""
    directory = Path(tempfile.mkdtemp(dir="/tmp"))
    yield directory
    shutil.rmtree(directory)


@pytest.fixture
def egress(monkeypatch: pytest.MonkeyPatch) -> RecordingEgress:
    """Make the instance's egress a recording fake, and return the fake."""
    fake = RecordingEgress()
    monkeypatch.setattr(
        "agent_proxy.mcp.EgressProxies", lambda client, config_root: fake
    )
    return fake


class RecordingProvided:
    """Provided credentials that record what built them and each retain."""

    def __init__(
        self, runner: object, audit: object, now: Callable[[], datetime]
    ) -> None:
        """Hold what the instance built it from."""
        self.runner = runner
        self.audit = audit
        self.now = now
        self.retained: list[Snapshot] = []

    def retain(self, snapshot: Snapshot) -> None:
        """Record the snapshot a reload put in force."""
        self.retained.append(snapshot)


@pytest.fixture
def provided(monkeypatch: pytest.MonkeyPatch) -> list[RecordingProvided]:
    """Make the instance's provided credentials recording fakes, and list them."""
    built: list[RecordingProvided] = []

    def build(
        runner: object, audit: object, now: Callable[[], datetime]
    ) -> RecordingProvided:
        built.append(RecordingProvided(runner, audit, now))
        return built[-1]

    monkeypatch.setattr("agent_proxy.mcp.ProvidedCredentials", build)
    return built


def _client(*left_cages: mock.MagicMock) -> mock.MagicMock:
    """Return a Docker client whose daemon holds left_cages and nothing else."""
    client = mock.MagicMock()
    client.containers.list.return_value = list(left_cages)
    return client


def _config(tmp_path: Path, document: dict[str, object]) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _sweeper_running(name: str = SWEEPER_THREAD) -> bool:
    return name in {thread.name for thread in threading.enumerate()}


def test_start_opens_the_stores_under_the_state_dir_and_serves_reloads(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """The stores live under the state directory, and the control socket reloads."""
    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client())
    try:
        reply = request_reload(state_dir / CONTROL_SOCKET_NAME)
    finally:
        instance.close()

    assert reply.ok is True
    assert (state_dir / "tokens.sqlite3").is_file()
    assert (state_dir / "credentials").is_dir()
    assert (state_dir / "audit").is_dir()
    assert (state_dir / "uploads.sqlite3").is_file()
    assert (state_dir / "uploads").is_dir()
    assert [verb for verb, _ in egress.calls[:2]] == ["ensure", "prune"]


def test_start_removes_a_temporary_upload_file_before_it_returns(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A PUT cut off by an earlier instance leaves a part; start removes it.

    The start sweep runs before the instance serves, so it never races a PUT.
    """
    store = UploadStore(state_dir, lambda: datetime.now(UTC))
    upload = store.create("ci-bot", "ci", 1)
    writer = store.open_fill(upload.upload_id, upload.secret, 16)
    writer.write(b"cut off")

    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client())
    try:
        parts = list((state_dir / "uploads").glob("*.part-*"))
        sweeping = _sweeper_running(UPLOAD_SWEEPER_THREAD)
    finally:
        instance.close()
        writer.abort()

    assert parts == []
    assert sweeping is True


def test_start_checks_the_uploads_directory_when_uploads_are_on(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """The self-check's uploads entry names the store's directory."""
    document = CONFIG | {"uploads_enabled": True}
    instance = Instance.start(state_dir, _config(tmp_path, document), _client())
    try:
        reply = request_check(state_dir / CONTROL_SOCKET_NAME, None)
    finally:
        instance.close()

    [report] = reply.reports
    assert [(entry["check"], entry["subject"]) for entry in report["checks"]] == [
        ("overflow_dir", CONFIG["overflow_dir"]),
        ("uploads_dir", str(state_dir / "uploads")),
    ]


def test_start_serves_checks_on_the_control_socket_and_audits_them(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A check request reaches the instance's self-check and writes one audit line."""
    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client())
    try:
        reply = request_check(state_dir / CONTROL_SOCKET_NAME, None)
        lines = list(tail(state_dir / "audit", 10))
    finally:
        instance.close()

    assert reply.ok is True
    [report] = reply.reports
    assert report["scope"] == "ci"
    assert [entry["check"] for entry in report["checks"]] == ["overflow_dir"]
    [line] = [json.loads(line) for line in lines]
    assert line["action"] == SELF_CHECK_TOOL
    assert line["scope"] == "ci"
    assert line["token_name"] is None


def test_start_from_a_config_naming_an_unstored_credential_warns_of_it(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The instance starts and serves a reload; its warnings name the credential."""
    monkeypatch.setattr(
        "agent_proxy.plugins.load_manifest", lambda client, reference: PR_VIEW
    )

    instance = Instance.start(
        state_dir, _config(tmp_path, UNSTORED_TOKEN_CONFIG), _client()
    )
    try:
        reply = request_reload(state_dir / CONTROL_SOCKET_NAME)
    finally:
        instance.close()

    assert instance.warnings == (unset_message("github-token"),)
    assert reply.ok is True
    assert reply.warnings == (unset_message("github-token"),)


def test_start_builds_one_provided_cache_over_the_runner_audit_and_utc_clock(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    provided: list[RecordingProvided],
) -> None:
    """The cache runs its providers through the cage runner and the audit log."""
    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client())
    instance.close()

    [cache] = provided
    assert isinstance(cache.runner, runner.CageRunner)
    assert isinstance(cache.audit, AuditWriter)
    assert cache.now().tzinfo is UTC
    assert cache.retained == []


def test_a_reload_retains_the_cache_for_the_snapshot_it_put_in_force(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    provided: list[RecordingProvided],
) -> None:
    """A successful reload calls retain once; a refused one does not."""
    path = _config(tmp_path, CONFIG)
    socket_path = state_dir / CONTROL_SOCKET_NAME
    instance = Instance.start(state_dir, path, _client())
    try:
        reloaded = request_reload(socket_path)
        path.write_text("scopes: {}\n", encoding="utf-8")
        refused = request_reload(socket_path)
    finally:
        instance.close()

    assert reloaded.ok is True
    assert refused.ok is False
    [cache] = provided
    [snapshot] = cache.retained
    assert snapshot.config == load_config(_config(tmp_path, CONFIG))


def test_close_removes_the_control_socket_and_stops_the_sweepers(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """After close, the control socket is gone and both sweeper threads have ended."""
    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client())

    instance.close()

    assert not (state_dir / CONTROL_SOCKET_NAME).exists()
    assert not _sweeper_running()
    assert not _sweeper_running(UPLOAD_SWEEPER_THREAD)


def test_a_config_the_build_refuses_raises_and_starts_nothing(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A refused config raises its ConfigError before any egress or socket."""
    broken = {key: value for key, value in CONFIG.items() if key != "scopes"}

    with pytest.raises(ConfigError):
        Instance.start(state_dir, _config(tmp_path, broken), _client())

    assert egress.calls == []
    assert not (state_dir / CONTROL_SOCKET_NAME).exists()


def test_a_control_socket_that_cannot_bind_raises_and_starts_no_sweeper(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A path that holds a directory refuses the control socket; no sweeper starts."""
    (state_dir / CONTROL_SOCKET_NAME).mkdir()

    with pytest.raises(ControlError):
        Instance.start(state_dir, _config(tmp_path, CONFIG), _client())

    assert not _sweeper_running()


def test_a_step_that_fails_closes_the_steps_started_before_it(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the sweeper cannot start, the control socket already bound is closed."""

    def refuse(self: object) -> None:
        raise RuntimeError("the sweeper thread cannot start")

    monkeypatch.setattr("agent_proxy.mcp.OverflowSweeper.start", refuse)

    with pytest.raises(RuntimeError, match="sweeper"):
        Instance.start(state_dir, _config(tmp_path, CONFIG), _client())

    assert not (state_dir / CONTROL_SOCKET_NAME).exists()


def test_an_upload_sweeper_that_cannot_start_stops_the_overflow_sweeper(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload sweeper starts after the overflow sweeper, which its failure stops."""

    def refuse(self: object) -> None:
        raise RuntimeError("the upload sweeper thread cannot start")

    monkeypatch.setattr("agent_proxy.mcp.UploadSweeper.start", refuse)

    with pytest.raises(RuntimeError, match="upload sweeper"):
        Instance.start(state_dir, _config(tmp_path, CONFIG), _client())

    assert not _sweeper_running()
    assert not (state_dir / CONTROL_SOCKET_NAME).exists()


def test_a_pinned_verifier_that_cannot_be_pulled_raises_and_starts_nothing(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed pull of the verifier stops the start before the live config."""
    monkeypatch.setattr(runner, "VERIFIER_IMAGE", PINNED_VERIFIER)
    client = _client()
    client.images.get.side_effect = docker.errors.ImageNotFound("no such image")
    client.images.pull.side_effect = docker.errors.APIError("manifest unknown")

    with pytest.raises(PluginImageError, match="manifest unknown"):
        Instance.start(state_dir, _config(tmp_path, CONFIG), client)

    client.images.pull.assert_called_once_with(PINNED_VERIFIER)
    assert egress.calls == []
    assert not (state_dir / CONTROL_SOCKET_NAME).exists()


def test_start_on_a_daemon_without_a_memory_limit_warns_before_the_config(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daemon's limit warning comes first, then the config's own warnings."""
    monkeypatch.setattr(
        "agent_proxy.plugins.load_manifest", lambda client, reference: PR_VIEW
    )
    client = _client()
    client.info.return_value = {"MemoryLimit": False, "PidsLimit": True}

    instance = Instance.start(
        state_dir, _config(tmp_path, UNSTORED_TOKEN_CONFIG), client
    )
    instance.close()

    assert instance.warnings == (
        "the Docker daemon cannot enforce a cage's memory limit, "
        "so each cage runs without one",
        unset_message("github-token"),
    )


def test_a_daemon_info_that_cannot_be_read_raises_and_starts_nothing(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A failed info call stops the start as a RunnerError before the live config."""
    client = _client()
    client.info.side_effect = docker.errors.APIError("info refused")

    with pytest.raises(runner.RunnerError, match="info refused"):
        Instance.start(state_dir, _config(tmp_path, CONFIG), client)

    assert egress.calls == []
    assert not (state_dir / CONTROL_SOCKET_NAME).exists()


def _left_cage(name: str) -> mock.MagicMock:
    cage = mock.MagicMock()
    cage.name = name
    return cage


def test_start_removes_each_left_cage_before_the_live_config_starts(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """Each cage is force-removed after the stores open and before any egress.

    The instance holds the name of each cage it removed.
    """
    cage = _left_cage("apx-left")
    seen_at_removal: list[object] = []
    cage.remove.side_effect = lambda force: seen_at_removal.append(
        (force, (state_dir / "audit").is_dir(), list(egress.calls))
    )

    instance = Instance.start(state_dir, _config(tmp_path, CONFIG), _client(cage))
    instance.close()

    assert seen_at_removal == [(True, True, [])]
    assert instance.removed_cages == ("apx-left",)
    assert instance.warnings == ()


def test_start_warns_of_a_left_cage_it_cannot_remove_between_its_other_warnings(
    state_dir: Path,
    tmp_path: Path,
    egress: RecordingEgress,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The daemon's limit warning, then the removal's, then the config's own."""
    monkeypatch.setattr(
        "agent_proxy.plugins.load_manifest", lambda client, reference: PR_VIEW
    )
    stuck = _left_cage("apx-stuck")
    stuck.remove.side_effect = docker.errors.APIError("removal refused")
    client = _client(stuck)
    client.info.return_value = {"MemoryLimit": False, "PidsLimit": True}

    instance = Instance.start(
        state_dir, _config(tmp_path, UNSTORED_TOKEN_CONFIG), client
    )
    instance.close()

    limit_warning, removal_warning, config_warning = instance.warnings
    assert "memory limit" in limit_warning
    assert "'apx-stuck'" in removal_warning
    assert "removal refused" in removal_warning
    assert config_warning == unset_message("github-token")
    assert instance.removed_cages == ()


def test_a_cage_listing_that_fails_raises_and_starts_nothing(
    state_dir: Path, tmp_path: Path, egress: RecordingEgress
) -> None:
    """A failed listing stops the start as a CageFailedError before the live config."""
    client = _client()
    client.containers.list.side_effect = docker.errors.APIError("listing refused")

    with pytest.raises(runner.CageFailedError, match="listing refused"):
        Instance.start(state_dir, _config(tmp_path, CONFIG), client)

    assert egress.calls == []
    assert not (state_dir / CONTROL_SOCKET_NAME).exists()

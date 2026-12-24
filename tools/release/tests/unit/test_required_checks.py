import json
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).parents[4]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
RULESET = REPO_ROOT / ".github" / "rulesets" / "required-checks.json"


def _workflow(workflow: str) -> dict[object, object]:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    return yaml.safe_load(text)


def _jobs(workflow: str) -> dict[str, dict[str, object]]:
    return _workflow(workflow)["jobs"]


def _check_names(workflow: str) -> set[str]:
    """Each job's check name: its name key when it has one, else its job id."""
    return {str(job.get("name", job_id)) for job_id, job in _jobs(workflow).items()}


def test_the_gate_needs_every_other_ci_job() -> None:
    """A job the gate does not need could fail while the required check passes."""
    jobs = _jobs("ci.yml")

    assert sorted(jobs["gate"]["needs"]) == sorted(set(jobs) - {"gate"})


def test_every_required_check_is_a_job_of_ci_or_changes() -> None:
    """A required context no job reports would hold every pull request forever."""
    ruleset = json.loads(RULESET.read_text(encoding="utf-8"))
    contexts = {
        check["context"]
        for rule in ruleset["rules"]
        if rule["type"] == "required_status_checks"
        for check in rule["parameters"]["required_status_checks"]
    }

    assert contexts
    assert contexts <= _check_names("ci.yml") | _check_names("changes.yml")


def test_a_pushed_release_tag_starts_the_release() -> None:
    """The release starts from the tag alone; PyYAML reads the key on as True."""
    assert _workflow("release.yml")[True] == {"push": {"tags": ["v*"]}}


def test_only_the_release_job_can_write_contents_and_packages() -> None:
    """A write permission at the top would reach every job the file gains."""
    workflow = _workflow("release.yml")
    [job] = _jobs("release.yml").values()

    assert workflow["permissions"] == {"contents": "read"}
    assert job["permissions"] == {"contents": "write", "packages": "write"}

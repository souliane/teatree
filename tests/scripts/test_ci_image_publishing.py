"""No pull request publishes a deploy image or pushes a tag another run reads; only main publishes.

The CI test image is the one image a pull request pushes, and only under a tag carrying its own number: the image name
is decided once, by the build job's `meta` step, whose shell the tests below run for every kind of run.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from tests._ci_workflows import (
    CI_WORKFLOW,
    IMAGE_BUILD_SCRIPT,
    PUBLISH_WORKFLOW,
    jobs,
    load_workflow,
    permissions,
    run_text,
    runs_on_pull_requests,
    steps,
    workflow_paths,
)

PUBLISHES = ("docker push", "--publish")
#: The CI test image's build job: the one job a pull request runs that may write packages and push.
TEST_IMAGE = (CI_WORKFLOW.name, "build-image")
_META_IMAGE = "${{ steps.meta.outputs.image }}"
#: What the meta step reads of the run; its shell is only judged for these bindings.
_RUN_FACTS = {
    "EVENT_NAME": "${{ github.event_name }}",
    "REF": "${{ github.ref }}",
    "PR_NUMBER": "${{ github.event.pull_request.number }}",
    "IS_FORK": "${{ github.event.pull_request.head.repo.fork }}",
    "ACTOR": "${{ github.actor }}",
    "REPOSITORY": "${{ github.repository }}",
}
_KEY = "0123abcd"
_BASH = shutil.which("bash") or "/bin/bash"
_SAME_REPO_PR = {"EVENT_NAME": "pull_request", "REF": "refs/pull/7/merge", "PR_NUMBER": "7", "IS_FORK": "false"}


def _pull_request_jobs() -> list[tuple[str, str, dict, dict]]:
    return [
        (path.name, name, workflow, job)
        for path in workflow_paths()
        for workflow in [load_workflow(path)]
        for name, job in jobs(workflow).items()
        if runs_on_pull_requests(workflow, job)
    ]


def _test_image_job() -> dict:
    return jobs(load_workflow())[TEST_IMAGE[1]]


def _meta() -> dict:
    return next(step for step in steps(_test_image_job()) if step.get("id") == "meta")


def _name_the_image(tmp_path: Path, run: dict[str, str]) -> subprocess.CompletedProcess[str]:
    facts = {"ACTOR": "someone", "REPOSITORY": "Owner/Repo", "KEY": _KEY, "PR_NUMBER": "", "IS_FORK": "", **run}
    outputs = tmp_path / "outputs"
    script = tmp_path / "meta.sh"
    script.write_text(_meta()["run"], encoding="utf-8")
    return subprocess.run(
        [_BASH, "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(outputs), **facts},
        capture_output=True,
        text=True,
        check=False,
    )


def _named(tmp_path: Path, run: dict[str, str]) -> dict[str, str]:
    assert _name_the_image(tmp_path, run).returncode == 0
    lines = (tmp_path / "outputs").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines)


def test_no_job_a_pull_request_runs_may_write_packages_but_the_test_images() -> None:
    writers = [
        (path, name)
        for path, name, workflow, job in _pull_request_jobs()
        if permissions(workflow, job).get("packages") == "write"
    ]

    assert writers == [TEST_IMAGE]


@pytest.mark.parametrize("publishes", PUBLISHES)
def test_no_job_a_pull_request_runs_publishes_but_the_test_images(publishes: str) -> None:
    pushing = [(path, name) for path, name, _workflow, job in _pull_request_jobs() if publishes in run_text(job)]

    assert pushing == ([TEST_IMAGE] if publishes == "docker push" else [])


def test_the_test_image_job_pushes_only_the_image_its_meta_step_names() -> None:
    pushing = [step for step in steps(_test_image_job()) if "docker push" in step.get("run", "")]
    pushes = [line.strip() for step in pushing for line in step["run"].splitlines() if "docker push" in line]

    assert pushing
    assert all(step["env"]["IMAGE"] == _META_IMAGE for step in pushing)
    assert pushes == ['docker push "$IMAGE"'] * len(pushing)


def test_the_meta_step_reads_the_run_facts_it_is_judged_on() -> None:
    assert {name: _meta()["env"][name] for name in _RUN_FACTS} == _RUN_FACTS


@pytest.mark.parametrize(
    ("run", "tag", "mode"),
    [
        (_SAME_REPO_PR, f"pr-7-{_KEY}", "registry"),
        ({**_SAME_REPO_PR, "IS_FORK": "true"}, f"pr-7-{_KEY}", "local"),
        ({**_SAME_REPO_PR, "ACTOR": "dependabot[bot]"}, f"pr-7-{_KEY}", "local"),
        ({"EVENT_NAME": "push", "REF": "refs/heads/main"}, f"main-{_KEY}", "registry"),
        ({"EVENT_NAME": "schedule", "REF": "refs/heads/main"}, f"main-{_KEY}", "registry"),
        ({"EVENT_NAME": "workflow_dispatch", "REF": "refs/heads/topic"}, f"local-{_KEY}", "local"),
    ],
    ids=["same-repository-pr", "fork-pr", "dependabot-pr", "main", "schedule", "dispatch-off-main"],
)
def test_a_run_pushes_only_a_tag_of_its_own(tmp_path: Path, run: dict[str, str], tag: str, mode: str) -> None:
    assert _named(tmp_path, run) == {"image": f"ghcr.io/owner/repo-test:{tag}", "mode": mode}


def test_a_pull_request_run_without_its_number_names_no_image(tmp_path: Path) -> None:
    named = _name_the_image(tmp_path, {**_SAME_REPO_PR, "PR_NUMBER": ""})

    assert named.returncode != 0
    assert not (tmp_path / "outputs").exists()


def test_only_main_runs_the_publishing_build() -> None:
    workflow = load_workflow(PUBLISH_WORKFLOW)
    publishing = {name for name, job in jobs(workflow).items() if f"{IMAGE_BUILD_SCRIPT} " in run_text(job)}
    with_publish = {name for name in publishing if "--publish" in run_text(jobs(workflow)[name])}

    assert with_publish
    assert all(not runs_on_pull_requests(workflow, jobs(workflow)[name]) for name in with_publish)
    assert {name for name, job in jobs(workflow).items() if permissions(workflow, job).get("packages")} == with_publish

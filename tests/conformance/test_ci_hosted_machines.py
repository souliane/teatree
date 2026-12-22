"""Every CI job runs on a GitHub-hosted machine unless a private copy names its own runner; the workflow's expressions
pick the base, the lanes and the verdict.

The expressions are read from the workflow and evaluated here with the operators they use, so a test fails on what a
run would do, not on how the expression is spelled.
"""

import ast
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from tests._ci_workflows import (
    DAILY,
    KINDS,
    REPO_ROOT,
    created_jobs,
    job_text,
    jobs,
    load_workflow,
    steps,
    workflow_paths,
)

HOSTED_RUNNER = "ubuntu-latest"
LINT_TOOLS = REPO_ROOT / "scripts/ci/install-lint-tools.sh"
_BASH = shutil.which("bash") or "/bin/bash"


def _read(context: dict, name: str) -> object:
    value: object = context
    for key in name.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _evaluate(node: ast.expr, context: dict) -> object:
    match node:
        case ast.BoolOp(op=op, values=values):
            results = [_evaluate(value, context) for value in values]
            deciding = (result for result in results if bool(result) is isinstance(op, ast.Or))
            return next(deciding, results[-1])
        case ast.UnaryOp(op=ast.Not(), operand=operand):
            return not _evaluate(operand, context)
        case ast.Compare(left=left, ops=[ast.Eq() | ast.NotEq() as op], comparators=[right]):
            lhs, rhs = _evaluate(left, context), _evaluate(right, context)
            if isinstance(lhs, str) and isinstance(rhs, str):
                lhs, rhs = lhs.casefold(), rhs.casefold()
            return (lhs == rhs) is isinstance(op, ast.Eq)
        case ast.Call(func=ast.Name(id=name), args=args):
            return _call(name, args, context)
        case ast.Constant(value=value):
            return value
        case ast.Attribute() | ast.Name():
            return _read(context, ast.unparse(node))
    pytest.fail(f"an operator these tests do not model: {ast.unparse(node)}")


def _call(name: str, args: list[ast.expr], context: dict) -> object:
    match name, args:
        case "always", []:
            return True
        case "cancelled", []:
            return False
        case "format", [ast.Constant(value=str(template)), arg]:
            return template.format(_evaluate(arg, context))
    pytest.fail(f"unmodeled Actions function: {name}")


def evaluate(expression: str, context: dict) -> object:
    body = re.fullmatch(r"\s*\$\{\{(.*)\}\}\s*", expression, re.DOTALL)
    assert body is not None, expression
    python = re.sub(r"!(?!=)", " not ", body[1].replace("&&", " and ").replace("||", " or "))
    return _evaluate(ast.parse(python.strip(), mode="eval").body, context)


def _workflow() -> dict:
    return load_workflow()


@pytest.mark.parametrize(
    ("private", "named", "runner"),
    [
        (True, None, HOSTED_RUNNER),
        (True, "own-machine", "own-machine"),
        (False, "own-machine", HOSTED_RUNNER),
        (None, "own-machine", HOSTED_RUNNER),
    ],
)
def test_only_a_private_copy_can_send_every_job_to_a_runner_of_its_own(
    private: bool | None, named: str | None, runner: str
) -> None:
    context = {"github": {"event": {"repository": {"private": private}}}, "vars": {"CI_RUNNER": named}}
    runners = {
        f"{path.name}:{name}": evaluate(job["runs-on"], context)
        for path in workflow_paths()
        for name, job in jobs(load_workflow(path)).items()
    }

    assert runners
    assert runners == dict.fromkeys(runners, runner)


def test_each_workflow_chooses_its_runner_in_one_place() -> None:
    assert {path.name: path.read_text(encoding="utf-8").count("vars.CI_RUNNER") for path in workflow_paths()} == {
        path.name: 1 for path in workflow_paths()
    }


@pytest.mark.parametrize(
    ("event", "schedule", "ref", "asked", "refresh"),
    [
        ("schedule", "17 6 * * 0", "refs/heads/main", None, "true"),
        ("schedule", "17 6 * * 1-6", "refs/heads/main", None, "false"),
        ("workflow_dispatch", None, "refs/heads/main", True, "true"),
        ("workflow_dispatch", None, "refs/heads/topic", True, "false"),
        ("workflow_dispatch", None, "refs/heads/main", False, "false"),
        ("push", None, "refs/heads/main", None, "false"),
    ],
)
def test_the_durations_refresh_runs_on_main_weekly_or_when_asked(
    tmp_path: Path, event: str, schedule: str | None, ref: str, asked: bool | None, refresh: str
) -> None:
    step = next(step for step in steps(jobs(_workflow())["preflight"]) if step.get("id") == "event")
    output = tmp_path / "output"
    context = {
        "github": {"event_name": event, "ref": ref, "event": {"schedule": schedule}},
        "inputs": {"refresh_durations": asked},
        "true": True,
    }
    env = {key: str(evaluate(value, context)).lower() for key, value in step["env"].items()}

    subprocess.run([_BASH, "-ec", step["run"]], env={**env, "GITHUB_OUTPUT": str(output)}, check=True)

    assert dict(line.split("=", 1) for line in output.read_text().splitlines())["refresh"] == refresh


@pytest.mark.parametrize("outputs", [{}, {"heavy": "true"}, {"heavy": "false"}])
def test_a_failed_preflight_emits_one_failing_required_check(outputs: dict[str, str]) -> None:
    workflow = _workflow()
    results: dict[str, dict[str, object]] = {name: {"result": "skipped"} for name in jobs(workflow)}
    results["preflight"] = {"result": "failure", "outputs": outputs}
    context = {"github": {"event_name": "pull_request"}, "needs": results}
    reporting = [
        job
        for name, job in jobs(workflow).items()
        if job.get("name", name) == "test"
        and any(status in job["if"] for status in ("always()", "failure()", "cancelled()"))
        and evaluate("${{ " + job["if"] + " }}", context)
    ]
    assert len(reporting) == 1
    (job,) = reporting
    assert job["strategy"]["matrix"] == {"python-version": ["3.13"]}
    guard = steps(job)[0]
    env = {key: str(_read(context, expression[3:-2].strip())) for key, expression in guard["env"].items()}
    verdict = subprocess.run(["/bin/sh", "-ec", guard["run"]], env=env, capture_output=True, text=True, check=False)
    assert verdict.returncode != 0
    assert "preflight" in verdict.stderr


@pytest.mark.parametrize("lint", ["workflows", "kubeconform"])
def test_a_lint_runs_on_every_run_but_the_daily_one_with_tools_it_checks_itself(lint: str) -> None:
    workflow = _workflow()

    assert {kind for kind in KINDS if lint in created_jobs(workflow, kind)} == set(KINDS) - {DAILY}
    assert "scripts/ci/install-lint-tools.sh" in job_text(jobs(workflow)[lint])


def test_a_bad_download_digest_stops_before_the_tool_is_installed(tmp_path: Path) -> None:
    tool = tmp_path / "actionlint"
    tool.write_text('#!/bin/sh\ntouch "$RUNNER_TEMP/executed"\n')
    tool.chmod(0o755)
    archive = tmp_path / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as fixture:
        fixture.add(tool, arcname=tool.name)
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nwhile [ "$1" != -o ]; do shift; done\ncp "$FIXTURE" "$2"\n')
    curl.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_PATH": str(tmp_path / "job-path"),
        "FIXTURE": str(archive),
        "LC_ALL": "C",
    }
    done = subprocess.run([_BASH, LINT_TOOLS], env=env, capture_output=True, text=True, check=False)
    assert done.returncode != 0
    assert "checksum" in done.stderr.lower()
    assert not any((tmp_path / "lint-tools").iterdir())
    assert not (tmp_path / "executed").exists()

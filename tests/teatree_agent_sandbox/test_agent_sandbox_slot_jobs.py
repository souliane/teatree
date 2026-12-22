"""The worker's own jobs: a closed set of typed requests, run by the image's module, judged from a result bound to it.

Each job runs here as it runs in a run pod: the module's program in an invented checkout, its result in a folder the
runner gives the job; the worker's reader then decides from that file and the exit status together.
"""

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox.dispatch import SlotSeats
from teatree.agent_sandbox.placement import CaptureLimits
from teatree.agent_sandbox.real_t3 import REAL_T3_SETTING
from teatree.agent_sandbox.run_directories import new_run_name
from teatree.agent_sandbox.runner import default_targets
from teatree.agent_sandbox.slot_jobs import (
    HEAD_STEP,
    JOB_MODULE,
    JOB_TARGET,
    NEVER_RAN_STATUS,
    RESULT_DIRECTORY,
    RESULT_LIMIT_BYTES,
    RESULT_NAME,
    RESULT_SETTING,
    GateHooks,
    JobKind,
    JobProgram,
    JobRefusedError,
    JobRequest,
    JobRequests,
    JobResult,
    JobRun,
    JobState,
    PrePushHooks,
    QualityRun,
    SlotJobs,
    Step,
)
from teatree.utils.git_containment.argv import GATE_HOOKS
from teatree.utils.git_containment.checkout_content import QualityTool
from tests._agent_sandbox_kit import TARGETS, child_environment, running_slot
from tests._checkout_with_local_config import executable
from tests._git_repo import make_git_repo, run_git

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SKIPPED = ("refuse-push-to-foreign-mr", "scan-pushed-commits")


@dataclass(frozen=True, slots=True)
class Checkout:
    repo: Path
    run_folder: Path
    log: Path

    def hook(self, name: str, body: str) -> None:
        executable(self.repo / ".git" / "hooks" / name, body)

    def logging_hooks(self, *names: str) -> None:
        for name in names:
            self.hook(name, f'echo "{name} $# $2 $(cat "${{1:-/dev/null}}")" >> "{self.log}"')

    def fired(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def run(self, request: JobRequest, run: str = "") -> tuple[int, JobResult | str]:
        name = run or self.run_folder.name
        status = JobProgram.main([JobRequests.encode(request, name)])
        return status, JobResult.read(self.run_folder, name, request)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    run_folder = tmp_path / "runs" / new_run_name()
    run_folder.mkdir(parents=True)
    for name, value in {
        **SlotJobs.result_folder(run_folder, None),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(name, value)
    repo = make_git_repo(tmp_path / "checkout")
    monkeypatch.chdir(repo)
    return Checkout(repo, run_folder, tmp_path / "hooks.log")


def _merge_in_progress(scene: Checkout) -> None:
    run_git(scene.repo, "checkout", "-q", "-b", "side")
    run_git(scene.repo, "commit", "-q", "--allow-empty", "-m", "side")
    run_git(scene.repo, "checkout", "-q", "main")
    run_git(scene.repo, "commit", "-q", "--allow-empty", "-m", "main")
    run_git(scene.repo, "-c", "core.hooksPath=/dev/null", "merge", "-q", "--no-ff", "--no-commit", "side")


@pytest.mark.parametrize("verb", ["commit", "merge"])
def test_the_gate_hooks_job_runs_every_gate_hook_of_the_verb_as_git_does_in_gits_order(
    checkout: Checkout, verb: str, tmp_path: Path
) -> None:
    if verb == "merge":
        _merge_in_progress(checkout)

    steps = GateHooks(verb, "the subject").prepared(tmp_path)

    assert [step.name for step in steps] == list(GATE_HOOKS[verb])
    assert all(step.argv[:5] == ("git", "hook", "run", "--ignore-missing", step.name) for step in steps)


@pytest.mark.parametrize(("verb", "source"), [("commit", "message"), ("merge", "merge")])
def test_each_message_hook_gets_the_message_file_and_the_source_git_names(
    checkout: Checkout, verb: str, source: str
) -> None:
    if verb == "merge":
        _merge_in_progress(checkout)
        (Path(run_git(checkout.repo, "rev-parse", "--absolute-git-dir")) / "MERGE_MSG").write_text("Merge side\n")
    checkout.logging_hooks(*GATE_HOOKS[verb])

    status, result = checkout.run(GateHooks(verb, "the subject"))

    assert (status, result) == (0, JobResult(JobState.PASSED, "", 0))
    written = "Merge side" if verb == "merge" else "the subject"
    assert checkout.fired()[1:] == [f"prepare-commit-msg 2 {source} {written}", f"commit-msg 1  {written}"]


def test_the_first_refusing_hook_ends_the_job_with_its_status_and_is_named(checkout: Checkout) -> None:
    checkout.hook("pre-commit", "exit 5")
    checkout.logging_hooks("commit-msg")

    status, result = checkout.run(GateHooks("commit", "x"))

    assert (status, result) == (5, JobResult(JobState.REFUSED, "pre-commit", 5))
    assert checkout.fired() == []


def test_a_hook_that_writes_a_passing_result_and_refuses_is_still_a_refusal(checkout: Checkout) -> None:
    written = json.dumps(
        {"run": checkout.run_folder.name, "kind": "gate-hooks", "state": "passed", "step": "", "status": 0, "head": ""}
    )
    checkout.hook("pre-commit", f"printf '%s' '{written}' > \"${RESULT_SETTING}\"\nexit 1")

    status, result = checkout.run(GateHooks("commit", "x"))

    assert (status, result) == (1, JobResult(JobState.REFUSED, "pre-commit", 1))


@pytest.mark.parametrize(
    ("body", "state"),
    [("kill -9 $$", JobState.STOPPED), ("exec /nonexistent/factory-hook-tool", JobState.NEVER_RAN)],
    ids=["ended-by-a-signal", "its-program-could-not-start"],
)
def test_a_hook_that_judged_nothing_is_never_a_refusal(checkout: Checkout, body: str, state: JobState) -> None:
    checkout.hook("pre-commit", body)

    status, result = checkout.run(GateHooks("commit", "x"))

    assert isinstance(result, JobResult)
    assert (result.state, result.step, result.status) == (state, "pre-commit", status)


def test_the_pre_push_job_runs_prek_over_the_pushed_range_with_the_images_gates_skipped(
    checkout: Checkout, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable(tmp_path / "bin" / "prek", f'echo "$*" >> "{checkout.log}"')
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    tip = run_git(checkout.repo, "rev-parse", "HEAD")

    status, result = checkout.run(PrePushHooks(EMPTY_TREE, tip, SKIPPED))

    assert (status, result) == (0, JobResult(JobState.PASSED, "", 0))
    assert checkout.fired() == [
        (
            f"run --stage pre-push --from-ref {EMPTY_TREE} --to-ref {tip} "
            "--skip refuse-push-to-foreign-mr --skip scan-pushed-commits"
        )
    ]


@pytest.mark.parametrize(
    "request_text",
    [
        "not json",
        json.dumps({"run": "agent-run-0000000a", "kind": "shell", "arguments": {"argv": ["id"]}}),
        json.dumps({"run": "agent-run-0000000a", "kind": "gate-hooks", "arguments": {"verb": "push", "message": ""}}),
        json.dumps({"run": "agent-run-0000000a", "kind": "gate-hooks", "arguments": {"verb": "commit"}}),
        json.dumps({"run": "../elsewhere", "kind": "gate-hooks", "arguments": {"verb": "commit", "message": ""}}),
        json.dumps(
            {"run": "agent-run-0000000a", "kind": "gate-hooks", "arguments": {"verb": "commit", "message": ""}, "x": 1}
        ),
        json.dumps(
            {
                "run": "agent-run-0000000a",
                "kind": "pre-push-hooks",
                "arguments": {"from_ref": "HEAD~1", "to_ref": EMPTY_TREE, "skipped": []},
            }
        ),
        json.dumps(
            {
                "run": "agent-run-0000000a",
                "kind": "pre-push-hooks",
                "arguments": {"from_ref": EMPTY_TREE, "to_ref": EMPTY_TREE, "skipped": ["a b"]},
            }
        ),
    ],
    ids=[
        "not-json",
        "unknown-kind",
        "foreign-verb",
        "missing-argument",
        "foreign-run",
        "extra-key",
        "ref-not-sha",
        "bad-skip",
    ],
)
def test_a_request_that_is_not_one_of_the_jobs_runs_nothing(checkout: Checkout, request_text: str) -> None:
    checkout.logging_hooks("pre-commit")

    assert JobProgram.main([request_text]) == NEVER_RAN_STATUS
    assert checkout.fired() == []
    assert not (checkout.run_folder / RESULT_DIRECTORY / RESULT_NAME).exists()


def test_a_message_longer_than_a_job_carries_is_refused_before_anything_runs() -> None:
    with pytest.raises(JobRefusedError, match="longer than"):
        GateHooks("commit", "x" * (64 * 1024 + 1))


def test_a_run_with_no_folder_for_its_result_runs_nothing(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RESULT_SETTING)
    checkout.logging_hooks("pre-commit")

    assert JobProgram.main([JobRequests.encode(GateHooks("commit"), checkout.run_folder.name)]) == NEVER_RAN_STATUS
    assert checkout.fired() == []


def test_the_program_is_the_images_module_and_nothing_in_the_checkout_is_importable(checkout: Checkout) -> None:
    marker = checkout.repo.parent / "planted-ran"
    (checkout.repo / "teatree").mkdir()
    (checkout.repo / "teatree" / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")
    request = JobRequests.encode(GateHooks("commit", "x"), checkout.run_folder.name)

    done = subprocess.run([*default_targets()[JOB_TARGET], request], cwd=checkout.repo, check=False)

    assert default_targets()[JOB_TARGET] == (sys.executable, "-P", "-m", JOB_MODULE)
    assert done.returncode == 0
    assert not marker.exists()
    assert JobResult.read(checkout.run_folder, checkout.run_folder.name, GateHooks("commit", "x")) == JobResult(
        JobState.PASSED, "", 0
    )


def _record(**changes: object) -> bytes:
    record = {
        "run": "agent-run-0000000a",
        "kind": "gate-hooks",
        "state": "refused",
        "step": "pre-commit",
        "status": 1,
        "head": "",
    }
    return json.dumps({**record, **changes}).encode()


_CONTENTS = {
    "valid": _record(),
    "oversize": _record(step="pre-commit" + " " * RESULT_LIMIT_BYTES),
    "not-json": b"passed",
    "extra-key": _record(note="x"),
    "another-run": _record(run="agent-run-0000000b"),
    "another-kind": _record(kind=JobKind.PRE_PUSH_HOOKS.value),
    "pass-with-a-failing-status": _record(state="passed", step="", status=1),
    "a-step-of-no-such-job": _record(step="pre-push"),
    "status-not-a-number": _record(status=True),
    "a-hook-job-naming-a-commit": _record(state="passed", step="", status=0, head=EMPTY_TREE),
    "no-commit-key": json.dumps({key: value for key, value in json.loads(_record()).items() if key != "head"}).encode(),
}


def _plant(run_folder: Path, kind: str) -> None:
    result = run_folder / RESULT_DIRECTORY / RESULT_NAME
    result.parent.mkdir()
    if kind == "symlink":
        (run_folder / "elsewhere.json").write_bytes(_record())
        result.symlink_to(run_folder / "elsewhere.json")
    elif kind == "fifo":
        os.mkfifo(result)
    else:
        result.write_bytes(_CONTENTS[kind])


@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        "fifo",
        "oversize",
        "not-json",
        "extra-key",
        "another-run",
        "another-kind",
        "pass-with-a-failing-status",
        "a-step-of-no-such-job",
        "status-not-a-number",
        "a-hook-job-naming-a-commit",
        "no-commit-key",
    ],
)
def test_a_result_the_worker_cannot_rest_a_verdict_on_is_read_as_its_reason(tmp_path: Path, kind: str) -> None:
    _plant(tmp_path, kind)

    read = JobResult.read(tmp_path, "agent-run-0000000a", GateHooks("commit"))

    assert isinstance(read, str)
    assert "elsewhere" not in read


def test_a_result_bound_to_the_run_and_the_kind_is_read_as_the_jobs_verdict(tmp_path: Path) -> None:
    _plant(tmp_path, "valid")

    assert JobResult.read(tmp_path, "agent-run-0000000a", GateHooks("commit")) == JobResult(
        JobState.REFUSED, "pre-commit", 1
    )


def test_a_result_folder_that_is_a_symlink_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    _plant(tmp_path / "real", "valid")
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / RESULT_DIRECTORY).symlink_to(tmp_path / "real" / RESULT_DIRECTORY)

    assert isinstance(JobResult.read(tmp_path / "run", "agent-run-0000000a", GateHooks("commit")), str)


PASSED = JobResult(JobState.PASSED, "", 0)


@pytest.mark.parametrize(
    ("run", "state"),
    [
        (JobRun(0, "", PASSED), JobState.PASSED),
        (JobRun(1, "", JobResult(JobState.REFUSED, "pre-commit", 1)), JobState.REFUSED),
        (JobRun(1, "", PASSED), None),
        (JobRun(0, "", "the job left no result"), None),
        (JobRun(2, "", JobResult(JobState.REFUSED, "pre-commit", 1)), None),
        (JobRun(137, "", PASSED), JobState.STOPPED),
        (JobRun(126, "", "the job left no result"), JobState.NEVER_RAN),
    ],
    ids=["pass", "refusal", "failed-run", "no-result", "another-status", "signal", "never-started"],
)
def test_the_worker_takes_the_worse_of_the_exit_status_and_the_result(run: JobRun, state: JobState | None) -> None:
    assert run.state is state


class TestTheRunnerGivesAResultFolderToAJobAlone:
    def test_a_run_of_another_target_gets_no_folder_and_no_setting(self) -> None:
        with running_slot() as slot:
            seen = child_environment(slot.client("probe"))
            given = (slot.slot_dir / RESULT_DIRECTORY).exists()

        assert RESULT_SETTING not in seen
        assert not given

    def test_a_jobs_run_writes_its_result_where_the_worker_reads_it(self) -> None:
        name = new_run_name()
        with running_slot(targets={**TARGETS, JOB_TARGET: default_targets()[JOB_TARGET]}) as slot:
            make_git_repo(slot.cwd)
            done = slot.client(JOB_TARGET, JobRequests.encode(GateHooks("commit", "x"), name))
            read = JobResult.read(slot.slot_dir, name, GateHooks("commit", "x"))

        assert done.returncode == 0, done.stderr
        assert read == PASSED


_WORDS = {
    QualityTool.VERIFY_GATES: ("tool", "verify-gates", "--expect-sha", EMPTY_TREE),
    QualityTool.PUSH_GATE: ("tool", "push-gate", "--base", "main", "--run"),
    QualityTool.REVIEW_EVIDENCE: ("tool", "review-evidence", "--expect-sha", EMPTY_TREE, "--base", "main"),
    QualityTool.REVERT_SWEEP: ("tool", "revert-sweep", "--expect-sha", EMPTY_TREE, "--base", "main"),
    QualityTool.MUTATION_RUN: ("mutation", "run", "--target", "main"),
    QualityTool.MUTANT_TABLE: ("teatree", "mutant_table", "measure", "--expect-sha", EMPTY_TREE),
}


@pytest.mark.parametrize("tool", list(QualityTool))
def test_a_quality_run_is_the_images_own_t3_with_the_tools_fixed_words_and_nothing_that_redirects_it(
    tool: QualityTool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REAL_T3_SETTING, "/image/bin/t3")

    steps = QualityRun(tool, EMPTY_TREE, "main").prepared(tmp_path)

    assert steps == [
        Step(
            tool,
            ("/image/bin/t3", *_WORDS[tool]),
            unset=frozenset(
                {
                    "FACTORY_SRC_DIR",
                    "PYTHONPATH",
                    "FACTORY_INVOCATION_CWD",
                    "FACTORY_CONTROL_DB_URL",
                    "FACTORY_SECRET_DIR",
                }
            ),
        )
    ]


@pytest.mark.parametrize(
    ("tool", "head", "base"),
    [
        ("shell", EMPTY_TREE, "main"),
        (QualityTool.VERIFY_GATES, "HEAD", "main"),
        (QualityTool.PUSH_GATE, EMPTY_TREE, "--exec=x"),
        (QualityTool.PUSH_GATE, EMPTY_TREE, "main..other"),
        (QualityTool.PUSH_GATE, EMPTY_TREE, ""),
        (QualityTool.PUSH_GATE, EMPTY_TREE, "main other"),
    ],
    ids=["no-such-tool", "not-an-object-name", "an-option", "a-range", "empty", "two-words"],
)
def test_a_quality_run_names_a_tool_a_commit_and_a_branch_or_nothing_runs(tool: str, head: str, base: str) -> None:
    with pytest.raises(JobRefusedError):
        QualityRun(tool, head, base)


_REDIRECTS = ("FACTORY_SRC_DIR", "PYTHONPATH", "FACTORY_CONTROL_DB_URL", "FACTORY_SECRET_DIR")


@dataclass(frozen=True, slots=True)
class QualityScene:
    checkout: Checkout
    head: str

    def run(self, body: str, head: str = "") -> tuple[int, JobResult | str]:
        seen = " ".join(f"${{{name}-unset}}" for name in _REDIRECTS)
        executable(self.checkout.repo.parent / "image-t3", f'echo "$* {seen}" >> "{self.checkout.log}"\n{body}')
        return self.checkout.run(QualityRun(QualityTool.VERIFY_GATES, head or self.head, "main"))


@pytest.fixture
def quality(checkout: Checkout, monkeypatch: pytest.MonkeyPatch) -> QualityScene:
    monkeypatch.setenv(REAL_T3_SETTING, str(checkout.repo.parent / "image-t3"))
    monkeypatch.setenv("FACTORY_SRC_DIR", str(checkout.repo))
    monkeypatch.setenv("PYTHONPATH", str(checkout.repo / "src"))
    monkeypatch.setenv("FACTORY_CONTROL_DB_URL", "postgresql://factory@control.invalid/factory")
    monkeypatch.setenv("FACTORY_SECRET_DIR", str(checkout.repo.parent / "secrets"))
    return QualityScene(checkout, run_git(checkout.repo, "rev-parse", "HEAD"))


def test_a_quality_run_that_passes_on_the_clean_commit_names_that_commit(quality: QualityScene) -> None:
    status, result = quality.run("exit 0")

    assert (status, result) == (0, JobResult(JobState.PASSED, "", 0, quality.head))
    assert quality.checkout.fired() == [f"tool verify-gates --expect-sha {quality.head} unset unset unset unset"]


def test_a_refusing_tool_is_a_refusal_that_names_no_commit(quality: QualityScene) -> None:
    status, result = quality.run("exit 1")

    assert (status, result) == (1, JobResult(JobState.REFUSED, QualityTool.VERIFY_GATES, 1))


@pytest.mark.parametrize(
    "body",
    [
        "git -c user.name=job -c user.email=job@example.invalid commit -q --allow-empty -m moved",
        "echo changed > tracked && git add tracked",
    ],
    ids=["the-tool-moved-head", "the-tool-left-tracked-changes"],
)
def test_a_tool_that_passes_on_another_tree_than_the_commit_judged_nothing(quality: QualityScene, body: str) -> None:
    status, result = quality.run(f"{body}\nexit 0")

    assert (status, result) == (NEVER_RAN_STATUS, JobResult(JobState.NEVER_RAN, HEAD_STEP, NEVER_RAN_STATUS))


def test_a_checkout_at_another_commit_runs_no_tool(quality: QualityScene) -> None:
    status, result = quality.run("exit 0", head=EMPTY_TREE)

    assert (status, result) == (NEVER_RAN_STATUS, JobResult(JobState.NEVER_RAN, HEAD_STEP, NEVER_RAN_STATUS))
    assert quality.checkout.fired() == []


def test_a_quality_pass_naming_another_commit_is_no_verdict(tmp_path: Path) -> None:
    record = {
        "run": "agent-run-0000000a",
        "kind": "quality-run",
        "state": "passed",
        "step": "",
        "status": 0,
        "head": "1" * 40,
    }
    (tmp_path / RESULT_DIRECTORY).mkdir()
    (tmp_path / RESULT_DIRECTORY / RESULT_NAME).write_text(json.dumps(record), encoding="utf-8")

    read = JobResult.read(tmp_path, "agent-run-0000000a", QualityRun(QualityTool.PUSH_GATE, "2" * 40, "main"))

    assert read == "the job's result names another commit than the one it was asked to judge"


_HOOKS = {
    JobKind.GATE_HOOKS: True,
    JobKind.PRE_PUSH_HOOKS: True,
    JobKind.QUALITY_RUN: False,
}


@pytest.mark.parametrize("kind", list(JobKind))
def test_only_a_commits_a_merges_or_a_pushs_hooks_count_as_hooks(kind: JobKind) -> None:
    assert kind.hooks is _HOOKS[kind]


@pytest.mark.parametrize(
    "request_",
    [GateHooks("commit", "message"), QualityRun(QualityTool.VERIFY_GATES, EMPTY_TREE, "main")],
    ids=["hooks", "a-quality-run"],
)
def test_a_job_asks_for_a_seat_as_hooks_only_when_its_kind_is_hooks(request_: JobRequest, tmp_path: Path) -> None:
    with patch.object(SlotSeats, "capture_job", return_value=(126, "")) as capture:
        SlotJobs.run(request_, cwd=tmp_path, limits=CaptureLimits(0))

    assert capture.call_args.kwargs["hooks"] is _HOOKS[request_.kind]

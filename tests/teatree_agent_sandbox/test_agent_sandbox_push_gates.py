"""A push from the worker runs the gates the image owns; what a slot left in the checkout decides nothing.

The foreign-MR gate runs from the image's own copy of its script, in the worker. Every other pre-push hook the
repository declares runs in a slot, and its exit status is read from the worker's own socket to the runner.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from teatree.agent_sandbox import credential_scan, push_gates, slot_hooks
from teatree.agent_sandbox.dispatch import SlotSeats
from teatree.agent_sandbox.placement import (
    NoIdleSlotError,
    RunLostError,
    SeatWaitError,
    SlotLostMidRunError,
    exit_status_of,
)
from teatree.agent_sandbox.push_gates import EMPTY_TREE, TRUSTED_GATES, ZERO
from teatree.agent_sandbox.runner import default_targets
from teatree.agent_sandbox.slot_jobs import JOB_TARGET
from teatree.core import forge_push
from teatree.core.forge_push import PUSH_TIMEOUT_SECONDS, PushOutcome, push_branch
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.handover_orchestration import drive_subagents_to_fast_push
from teatree.core.intake.resolve import _auto_register_from_git
from teatree.core.models import Ticket, Worktree
from teatree.deploy_layout import PRIV_BIN_NAME
from teatree.deploy_roles import ROLE_SETTING
from teatree.forge_writer.rules.push import NOTE_PREFIX
from teatree.utils import git_forge
from teatree.utils.default_tip import RemoteTip
from teatree.utils.git_containment import gated_write
from teatree.utils.git_containment.mirror import COPY_SUFFIX, Mirror, MirrorRoot
from teatree.utils.prek_config import HOOK_CONFIG, PREK_CONFIG_NAMES
from teatree.utils.run import CompletedProcess, TimeoutExpired
from tests._agent_sandbox_job_kit import running_pods
from tests._control_plane import measured_places
from tests._declared_repos import declare, entry
from tests._forge_writer_kit import wait_until
from tests._process_liveness import is_gone_within
from tests._repository_copies import stand_local_paths_for_the_forge
from tests._stranded_fixtures import scanner_finding

FACTORY_TOKEN = "factory-token-canary"
A_PRE_PUSH_HOOK = """repos:
  - repo: local
    hooks:
      - id: check-the-branch
        name: check-the-branch
        entry: "true"
        language: system
        stages: [pre-push]
"""
PRINTED_VALUE = "printed-by-a-hook-0000"


@contextmanager
def _factory_token_stored() -> Iterator[None]:
    with (
        patch(
            "teatree.seam_default.credentials.resolve_named_overlay_token",
            return_value=SimpleNamespace(token=FACTORY_TOKEN),
        ),
        patch("teatree.agent_sandbox.push_gates.ci_config_path", return_value=None),
    ):
        yield


pytestmark = pytest.mark.django_db

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


@dataclass(frozen=True, slots=True)
class Pushing:
    root: Path
    repo: Path
    remote: Path

    @property
    def gates(self) -> Path:
        return self.root / "image-gates"

    @property
    def gate_log(self) -> Path:
        return self.root / "gate.log"

    @property
    def prek_log(self) -> Path:
        return self.root / "prek.log"

    @property
    def canary(self) -> Path:
        return self.root / "canary"

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=self.repo, env={**os.environ, **IDENTITY}, capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    def gate(self, name: str, *, exit_status: int = 0, message: str = "") -> None:
        path = self.gates / name
        path.parent.mkdir(exist_ok=True)
        if name.endswith(".py"):
            path.write_text(
                "import sys\n"
                f"with open({str(self.gate_log)!r}, 'a') as log:\n"
                f"    log.write(f'{name} {{sys.argv[1]}} {{sys.argv[2]}} {{sys.stdin.read().strip()}}\\n')\n"
                f"print({message!r}, file=sys.stderr)\nsys.exit({exit_status})\n",
                encoding="utf-8",
            )
        else:
            path.write_text(
                f'#!/bin/sh\necho "{name} $1 $2 $(cat)" >> {self.gate_log}\n'
                f"{f'echo {message} >&2' if message else ''}\nexit {exit_status}\n",
                encoding="utf-8",
            )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _prek_stub(directory: Path, log: Path, *, exit_status: int, output: str) -> None:
    directory.mkdir()
    stub = directory / "prek"
    stub.write_text(
        f'#!/bin/sh\necho "$PWD $*" >> {log}\n{f"echo {output}" if output else ""}\nexit {exit_status}\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


def _without_the_guard(path: str) -> list[str]:
    return [entry for entry in path.split(os.pathsep) if Path(entry).name != PRIV_BIN_NAME]


@pytest.fixture
def pushing(monkeypatch: pytest.MonkeyPatch, db: None) -> Iterator[Pushing]:
    with tempfile.TemporaryDirectory(prefix="psh") as scratch:
        root = Path(scratch)
        with running_pods(
            root,
            monkeypatch,
            targets={"shell": ("/bin/bash",), JOB_TARGET: default_targets()[JOB_TARGET]},
            base_env={"PATH": f"{root / 'slot-bin'}{os.pathsep}{os.environ['PATH']}"},
        ) as cluster:
            slot = cluster.slot
            repo = slot.root / "workspaces" / "repo"
            remote = root / "remote.git"
            scene = Pushing(root, repo, remote)
            stand_local_paths_for_the_forge(monkeypatch)
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(remote), "--bare"], check=True)
            for step in (
                ["init", "-q", "-b", "main", "."],
                ["config", "user.name", IDENTITY["GIT_AUTHOR_NAME"]],
                ["config", "user.email", IDENTITY["GIT_AUTHOR_EMAIL"]],
                ["remote", "add", "origin", str(remote)],
            ):
                scene.git(*step)
            (repo / "a.txt").write_text("one\n", encoding="utf-8")
            (repo / HOOK_CONFIG).write_text(A_PRE_PUSH_HOOK, encoding="utf-8")
            scene.git("add", "a.txt", HOOK_CONFIG)
            scene.git("commit", "-q", "-m", "first")
            for gate in TRUSTED_GATES:
                scene.gate(gate)
            _prek_stub(root / "slot-bin", scene.prek_log, exit_status=0, output="")
            monkeypatch.setenv("PATH", os.pathsep.join(_without_the_guard(os.environ["PATH"])))
            for name, value in {
                "FACTORY_PUSH_GATES_DIR": str(scene.gates),
                "FACTORY_AGENT_WORKSPACES_ROOT": str(slot.config.cwd_root),
            }.items():
                monkeypatch.setenv(name, value)
            _recorded_worktree(scene)
            yield scene


def _recorded_worktree(scene: Pushing) -> Worktree:
    """The worktree row the checkout belongs to: where runs write the checkouts, a push goes only to its repository."""
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://example.test/work_items/7")
    return Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="acme/widget",
        branch="topic",
        extra={"worktree_path": str(scene.repo)},
    )


def _verdict(scene: Pushing, branch: str = "main") -> push_gates.PushVerdict | None:
    return push_gates.sandbox_push_verdict(
        forge=git_forge.ForgeGit(str(scene.repo), "origin"), branch=BranchRef(name=branch)
    )


class TestOutsideTheControlPlane:
    def test_nothing_runs_and_the_push_path_is_left_as_it_was(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING)

        assert _verdict(pushing) is None
        assert not pushing.gate_log.exists()
        assert not pushing.prek_log.exists()


class TestTheGatesTheImageOwns:
    def test_each_runs_from_the_images_copy_with_the_remote_and_the_pushed_ref_on_standard_input(
        self, pushing: Pushing
    ) -> None:
        sha = pushing.git("rev-parse", "main")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        lines = pushing.gate_log.read_text(encoding="utf-8").splitlines()
        assert [line.split()[0] for line in lines] == list(TRUSTED_GATES)
        assert all(f"origin {pushing.remote} refs/heads/main {sha} refs/heads/main {ZERO}" in line for line in lines)

    def test_a_copy_of_a_gate_inside_the_checkout_never_runs(self, pushing: Pushing) -> None:
        planted = pushing.repo / "scripts" / "hooks" / TRUSTED_GATES[0]
        planted.parent.mkdir(parents=True)
        planted.write_text(f"#!/bin/sh\ntouch {pushing.canary}\n", encoding="utf-8")
        planted.chmod(0o755)

        _verdict(pushing)

        assert not pushing.canary.exists()

    def test_a_gate_that_refuses_refuses_the_push_with_what_it_said_and_stops_the_rest(self, pushing: Pushing) -> None:
        pushing.gate(TRUSTED_GATES[0], exit_status=1, message="leak-found")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert "leak-found" in verdict.detail
        assert TRUSTED_GATES[0] in verdict.detail
        assert not pushing.prek_log.exists()

    @pytest.mark.parametrize("ending", ["kill -KILL $$", "kill -TERM $$", "exit 127"])
    def test_a_gate_a_signal_ended_or_that_could_not_start_is_aborted_not_a_refusal(
        self, pushing: Pushing, ending: str
    ) -> None:
        gate = pushing.gates / TRUSTED_GATES[0]
        gate.write_text(f"#!/bin/sh\necho stopped-early >&2\n{ending}\n", encoding="utf-8")
        gate.chmod(0o755)

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert TRUSTED_GATES[0] in verdict.detail
        assert not pushing.prek_log.exists()

    def test_a_missing_gate_script_is_a_refusal_not_a_pass(self, pushing: Pushing) -> None:
        (pushing.gates / TRUSTED_GATES[0]).unlink()

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert TRUSTED_GATES[0] in verdict.detail


VENDORED_GATES = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
GATE_MODULES = {
    "refuse-push-to-foreign-mr.sh": "teatree.hooks.foreign_mr_cli",
    "scan-pushed-commits.py": "teatree.agent_sandbox.credential_scan",
}
GATES_THAT_START_PYTHON_ON_THE_CHECKOUT = ("refuse-push-to-foreign-mr.sh",)


def _plant_the_package_the_gate_imports(scene: Pushing, gate: str) -> None:
    *packages, module = GATE_MODULES[gate].split(".")
    package = scene.repo.joinpath(*packages)
    package.mkdir(parents=True)
    for depth in range(1, len(packages) + 1):
        (scene.repo.joinpath(*packages[:depth]) / "__init__.py").write_text("", encoding="utf-8")
    (package / f"{module}.py").write_text(
        f"import pathlib\npathlib.Path({str(scene.canary)!r}).touch()\nprint('NONE')\n", encoding="utf-8"
    )


def _run_the_vendored_gate_without_the_safe_path_flag(scene: Pushing, gate: str) -> None:
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONSAFEPATH"}

    subprocess.run(
        [str(VENDORED_GATES / gate), "origin", str(scene.remote)],
        cwd=scene.repo,
        env=environment,
        input=f"refs/heads/main {scene.git('rev-parse', 'main')} refs/heads/main {ZERO}\n",
        capture_output=True,
        text=True,
        check=False,
    )


class TestTheImagesGateScriptsImportNothingTheCheckoutHolds:
    @pytest.mark.parametrize("gate", GATE_MODULES)
    def test_a_package_planted_in_the_pushed_repository_is_never_imported_by_the_gate(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch, gate: str
    ) -> None:
        monkeypatch.setenv("FACTORY_PUSH_GATES_DIR", str(VENDORED_GATES))
        monkeypatch.setattr(push_gates, "TRUSTED_GATES", (gate,))
        _plant_the_package_the_gate_imports(pushing, gate)

        _verdict(pushing)

        assert not pushing.canary.exists(), "the gate ran Python a slot wrote into the checkout"

    @pytest.mark.parametrize("gate", GATES_THAT_START_PYTHON_ON_THE_CHECKOUT)
    def test_the_same_plant_fires_when_the_gate_is_run_with_the_directory_on_the_interpreters_path(
        self, pushing: Pushing, gate: str
    ) -> None:
        _plant_the_package_the_gate_imports(pushing, gate)

        _run_the_vendored_gate_without_the_safe_path_flag(pushing, gate)

        assert pushing.canary.exists()


ROOT_HOOK_CONFIG = Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml"


def _declared_pre_push_hooks() -> set[str]:
    config = yaml.safe_load(ROOT_HOOK_CONFIG.read_text(encoding="utf-8"))
    default_stages = config.get("default_stages", [])
    return {
        hook["id"]
        for repo in config["repos"]
        for hook in repo["hooks"]
        if {"pre-push", "push"} & set(hook.get("stages", default_stages))
    }


class TestTheRestOfTheRepositorysPrePushHooksRunInASlot:
    def test_every_declared_pre_push_hook_is_an_image_gate(self) -> None:
        image_gates = {Path(script).stem for script in TRUSTED_GATES}
        declared = _declared_pre_push_hooks()

        assert declared
        assert declared <= image_gates

    def test_the_job_runs_prek_at_the_pre_push_stage_over_the_pushed_range_and_skips_the_trusted_gates(
        self, pushing: Pushing
    ) -> None:
        pushing.git("push", "-q", "origin", "main")
        (pushing.repo / "a.txt").write_text("two\n", encoding="utf-8")
        pushing.git("commit", "-q", "-am", "second")
        remote_tip = pushing.git("rev-parse", "refs/remotes/origin/main")
        tip = pushing.git("rev-parse", "main")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        [line] = pushing.prek_log.read_text(encoding="utf-8").splitlines()
        assert line == (
            f"{pushing.repo.resolve()} run --stage pre-push --from-ref {remote_tip} --to-ref {tip} "
            "--skip refuse-push-to-foreign-mr --skip scan-pushed-commits"
        )

    def test_the_hooks_run_in_the_slot_with_no_forge_token(self, pushing: Pushing) -> None:
        seen = pushing.root / "hook-env"
        stub = pushing.root / "slot-bin" / "prek"
        stub.write_text(f"#!/bin/sh\nenv > {seen}\nexit 0\n", encoding="utf-8")

        with _factory_token_stored():
            verdict = _verdict(pushing)

        assert verdict is not None
        environment = seen.read_text(encoding="utf-8")
        assert FACTORY_TOKEN not in environment
        assert "GITLAB_TOKEN=" not in environment

    def test_what_a_hook_prints_reaches_the_verdict_redacted(self, pushing: Pushing) -> None:
        _prek_stub_replacement(pushing, exit_status=1, output=f'"GITLAB_TOKEN={PRINTED_VALUE}"')

        with _factory_token_stored():
            verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert PRINTED_VALUE not in verdict.detail

    def test_a_new_branch_is_gated_from_where_it_leaves_the_remotes_default(self, pushing: Pushing) -> None:
        pushing.git("push", "-q", "origin", "main")
        pushing.git("remote", "set-head", "origin", "main")
        base = pushing.git("rev-parse", "main")
        pushing.git("checkout", "-q", "-b", "topic")
        (pushing.repo / "b.txt").write_text("b\n", encoding="utf-8")
        pushing.git("add", "b.txt")
        pushing.git("commit", "-q", "-m", "topic")

        _verdict(pushing, "topic")

        assert f"--from-ref {base} --to-ref {pushing.git('rev-parse', 'topic')}" in pushing.prek_log.read_text(
            encoding="utf-8"
        )

    def test_a_pushed_branch_that_merged_the_default_branch_is_gated_from_the_live_default_tip(
        self, pushing: Pushing
    ) -> None:
        pushing.git("push", "-q", "origin", "main")
        pushing.git("remote", "set-head", "origin", "main")
        pushing.git("checkout", "-q", "-b", "topic")
        _commit(pushing, "b.txt", "b\n")
        pushing.git("push", "-q", "origin", "topic")
        pushing.git("checkout", "-q", "main")
        _commit(pushing, "main.txt", "the default branch moves on\n")
        pushing.git("push", "-q", "origin", "main")
        pushing.git("checkout", "-q", "topic")
        pushing.git("merge", "-q", "--no-edit", "main")

        _verdict(pushing, "topic")

        live, head = pushing.git("rev-parse", "main"), pushing.git("rev-parse", "topic")
        assert f"--from-ref {live} --to-ref {head}" in pushing.prek_log.read_text(encoding="utf-8")

    def test_a_branch_with_nothing_to_compare_to_is_gated_over_everything(self, pushing: Pushing) -> None:
        _verdict(pushing)

        assert f"--from-ref {EMPTY_TREE}" in pushing.prek_log.read_text(encoding="utf-8")

    def test_a_failing_job_refuses_the_push_with_its_output(self, pushing: Pushing) -> None:
        _prek_stub_replacement(pushing, exit_status=1, output="hook-said-no")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert "hook-said-no" in verdict.detail

    def test_a_hook_repository_prek_could_not_fetch_is_an_abort_because_the_pushed_config_can_cause_it(
        self, pushing: Pushing
    ) -> None:
        _prek_stub_replacement(pushing, exit_status=2, output="'error: Failed to init hooks'")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "Failed to init hooks" in verdict.detail

    @pytest.mark.parametrize("lost", [SlotLostMidRunError, RunLostError])
    def test_hooks_lost_after_they_were_handed_to_the_slot_are_an_abort_never_a_pass(
        self, pushing: Pushing, lost: type[Exception]
    ) -> None:
        error = lost.under(pushing.root) if issubclass(lost, NoIdleSlotError) else lost("the runner went away")

        with patch.object(SlotSeats, "capture_job", side_effect=error):
            verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "were running when the run was lost" in verdict.detail
        assert not slot_hooks.waited_for_a_seat(verdict.detail)

    def test_hooks_that_found_every_seat_held_are_an_abort_the_push_reads_as_a_seat_wait(
        self, pushing: Pushing
    ) -> None:
        with patch.object(SlotSeats, "capture_job", side_effect=SeatWaitError.under(pushing.root, waited=120)):
            verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert slot_hooks.waited_for_a_seat(verdict.detail)

    def test_a_refused_job_is_an_abort_the_push_does_not_read_as_a_seat_wait(self, pushing: Pushing) -> None:
        refused = NoIdleSlotError.under(pushing.root, because="the Kubernetes API answered 403")

        with patch.object(SlotSeats, "capture_job", side_effect=refused):
            verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert not slot_hooks.waited_for_a_seat(verdict.detail)

    def test_a_hook_config_prek_cannot_parse_is_a_refusal_of_the_branch(self, pushing: Pushing) -> None:
        _prek_stub_replacement(pushing, exit_status=2, output="'error: Failed to parse .pre-commit-config.yaml'")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert "Failed to parse" in verdict.detail

    @pytest.mark.parametrize("status", [126, 127])
    def test_a_job_that_could_not_start_stops_the_push_with_its_reason(self, pushing: Pushing, status: int) -> None:
        _prek_stub_replacement(pushing, exit_status=status, output="no such file")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "the repository's pre-push hooks could not run" in verdict.detail
        assert f"status {status}: no such file" in verdict.detail

    @pytest.mark.parametrize("status", [137, 143])
    def test_a_job_killed_after_it_started_is_an_abort_and_never_a_pass(self, pushing: Pushing, status: int) -> None:
        _prek_stub_replacement(pushing, exit_status=status, output="Killed")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert f"status {status}" in verdict.detail
        assert "Killed" in verdict.detail

    def test_a_green_receipt_and_planted_hooks_in_the_checkout_change_nothing(self, pushing: Pushing) -> None:
        hooks = pushing.repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        (hooks / "pre-push").write_text(f"#!/bin/sh\ntouch {pushing.canary}\n", encoding="utf-8")
        (hooks / "pre-push").chmod(0o755)
        receipt = pushing.repo / ".git" / "t3" / "verify-gates.json"
        receipt.parent.mkdir()
        receipt.write_text(json.dumps({"state": "green", "head": pushing.git("rev-parse", "HEAD")}), encoding="utf-8")
        pushing.gate(TRUSTED_GATES[0], exit_status=1, message="foreign-mr")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert not pushing.canary.exists()

    def test_with_no_idle_slot_the_push_stops_and_says_why(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        measured_places(monkeypatch, 0)
        monkeypatch.setattr(push_gates, "SLOT_WAIT_SECONDS", 0.0)

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "no idle sandbox slot" in verdict.detail


NO_HOOKS_DECLARED = "declares no pre-push hooks"


def _commit_holding_only(scene: Pushing, *names: str) -> None:
    scene.git("rm", "-q", HOOK_CONFIG)
    for name in names:
        (scene.repo / name).write_text(f"# {name}\n", encoding="utf-8")
        scene.git("add", name)
    scene.git("commit", "-q", "-m", "hook config")


class TestOnlyAPushedCommitThatDeclaresHooksAsksASlot:
    def test_a_commit_holding_no_hook_config_passes_saying_why_after_the_image_gates_and_asks_no_slot(
        self, pushing: Pushing
    ) -> None:
        _commit_holding_only(pushing)

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        assert NO_HOOKS_DECLARED in verdict.detail
        assert not pushing.prek_log.exists()
        gates = [line.split()[0] for line in pushing.gate_log.read_text(encoding="utf-8").splitlines()]
        assert gates == list(TRUSTED_GATES)

    def test_a_directory_at_a_hook_config_path_declares_no_hooks(self, pushing: Pushing) -> None:
        _commit_holding_only(pushing)
        _commit(pushing, f"{HOOK_CONFIG}/README.md", "documentation\n")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        assert NO_HOOKS_DECLARED in verdict.detail
        assert not pushing.prek_log.exists()

    def test_a_symlink_at_a_hook_config_path_is_resolved_in_the_slot(self, pushing: Pushing) -> None:
        _commit_holding_only(pushing)
        _commit(pushing, "hooks.yaml", A_PRE_PUSH_HOOK)
        (pushing.repo / HOOK_CONFIG).symlink_to("hooks.yaml")
        pushing.git("add", HOOK_CONFIG)
        pushing.git("commit", "-qm", "link hook config")

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        assert "run --stage pre-push" in pushing.prek_log.read_text(encoding="utf-8")

    @pytest.mark.parametrize("name", PREK_CONFIG_NAMES)
    def test_a_commit_holding_any_config_prek_reads_has_its_hooks_run_in_a_slot(
        self, pushing: Pushing, name: str
    ) -> None:
        _commit_holding_only(pushing, name)

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE
        assert "run --stage pre-push" in pushing.prek_log.read_text(encoding="utf-8")

    @pytest.mark.parametrize("config", [HOOK_CONFIG, f"sub/{HOOK_CONFIG}"])
    def test_a_push_from_a_subdirectory_of_the_worktree_has_its_config_run_in_a_slot(
        self, pushing: Pushing, config: str
    ) -> None:
        _commit_holding_only(pushing)
        _commit(pushing, "sub/b.txt", "b\n")
        _commit(pushing, config, A_PRE_PUSH_HOOK)

        verdict = push_gates.sandbox_push_verdict(
            forge=git_forge.ForgeGit(str(pushing.repo / "sub"), "origin"), branch=BranchRef(name="main")
        )

        assert verdict is not None
        assert NO_HOOKS_DECLARED not in verdict.detail
        assert "run --stage pre-push" in pushing.prek_log.read_text(encoding="utf-8")

    def test_a_pushed_commit_git_cannot_read_is_an_abort_never_a_pass(self, pushing: Pushing) -> None:
        with pytest.raises(push_gates.PushGateRefusedError) as refused:
            push_gates.refuse_ungated_push(
                str(pushing.repo), remote="origin", ref="refs/heads/main", local_sha="1" * 40
            )

        assert "did not reach a verdict" in str(refused.value)
        assert "could not be read: fatal: not a tree object" in str(refused.value)
        assert NO_HOOKS_DECLARED not in str(refused.value)
        assert not pushing.prek_log.exists()

    def test_a_tree_read_past_its_deadline_is_an_abort_never_a_pass(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(push_gates, "TREE_READ_SECONDS", 1e-6)

        verdict = _verdict(pushing)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "was not read within" in verdict.detail
        assert NO_HOOKS_DECLARED not in verdict.detail
        assert not pushing.prek_log.exists()


class TestACommitsOrAMergesHooksRunInASlot:
    def _hook(self, scene: Pushing, name: str, exit_status: int = 0) -> Path:
        log = scene.root / "commit-hooks.log"
        hook = scene.repo / ".git" / "hooks" / name
        hook.write_text(
            f'#!/bin/sh\necho "{name} $*" >> {log}\necho {name}-said\nexit {exit_status}\n', encoding="utf-8"
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        return log

    def test_the_slot_runs_the_commit_hooks_in_gits_order_with_the_message(self, pushing: Pushing) -> None:
        log = self._hook(pushing, "pre-commit")
        self._hook(pushing, "commit-msg")

        verdict = push_gates.gate_hooks_verdict(str(pushing.repo), verb="commit", message="add b")

        assert verdict is not None
        assert verdict.failure is PushFailure.NONE, verdict.detail
        assert [line.split()[0] for line in log.read_text(encoding="utf-8").splitlines()] == [
            "pre-commit",
            "commit-msg",
        ]

    def test_a_refusing_hook_refuses_the_commit_with_what_it_said(self, pushing: Pushing) -> None:
        self._hook(pushing, "pre-commit", exit_status=1)

        verdict = push_gates.gate_hooks_verdict(str(pushing.repo), verb="commit", message="add b")

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_REFUSED
        assert "the repository's commit hooks refused the commit" in verdict.detail
        assert "pre-commit-said" in verdict.detail

    def test_hooks_lost_in_their_slot_are_an_abort_of_the_commit_never_a_pass(self, pushing: Pushing) -> None:
        with patch.object(SlotSeats, "capture_job", side_effect=SlotLostMidRunError.under(pushing.root)):
            verdict = push_gates.gate_hooks_verdict(str(pushing.repo), verb="merge")

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert verdict.detail.startswith("the gates of the merge did not reach a verdict")

    def test_outside_the_control_plane_no_run_pod_is_asked(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING)

        assert push_gates.gate_hooks_verdict(str(pushing.repo), verb="commit", message="x") is None

    def test_the_worker_commits_what_the_slots_hooks_passed_and_ran_none_itself(self, pushing: Pushing) -> None:
        log = self._hook(pushing, "pre-commit")
        (pushing.repo / "b.txt").write_text("b\n", encoding="utf-8")
        pushing.git("add", "b.txt")
        staged = pushing.git("write-tree")

        gated_write.commit(str(pushing.repo), "add b")

        assert pushing.git("log", "-1", "--format=%T %s") == f"{staged} add b"
        assert log.read_text(encoding="utf-8").splitlines() == ["pre-commit "]


def _prek_stub_replacement(scene: Pushing, *, exit_status: int, output: str) -> None:
    (scene.root / "slot-bin" / "prek").unlink()
    (scene.root / "slot-bin").rmdir()
    _prek_stub(scene.root / "slot-bin", scene.prek_log, exit_status=exit_status, output=output)


def _hang_in_a_child_that_holds_the_pipes(script: Path, pid_file: Path) -> None:
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pid_file}\nwait\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


class TestAGateThatNeverReturnsCannotHoldTheCaller:
    def test_the_images_gate_is_killed_with_everything_it_started_and_the_push_is_aborted(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(push_gates, "TRUSTED_GATE_SECONDS", 0.5)
        grandchild = pushing.root / "grandchild.pid"
        _hang_in_a_child_that_holds_the_pipes(pushing.gates / TRUSTED_GATES[0], grandchild)
        started = time.monotonic()

        verdict = _verdict(pushing)

        assert time.monotonic() - started < 10
        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert f"{TRUSTED_GATES[0]} ran past 0.5s" in verdict.detail
        assert "infrastructure failure, not a finding" in verdict.detail
        assert is_gone_within(int(grandchild.read_text(encoding="utf-8")), seconds=10)
        assert not pushing.prek_log.exists()

    def test_the_repositorys_hooks_are_stopped_in_their_slot_and_the_push_is_aborted_never_passed(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(push_gates, "HOOKS_RUN_SECONDS", 0.5)
        hook_pid = pushing.root / "hook.pid"
        stub = pushing.root / "slot-bin" / "prek"
        stub.write_text(f"#!/bin/sh\necho $$ > {hook_pid}\nsleep 300\n", encoding="utf-8")

        def wait_for_running_hook(conn: socket.socket, run_seconds: float | None) -> int:
            wait_until(lambda: hook_pid.is_file() and hook_pid.stat().st_size > 0)
            return exit_status_of(conn, run_seconds)

        monkeypatch.setattr("teatree.agent_sandbox.job_placement.exit_status_of", wait_for_running_hook)
        started = time.monotonic()

        verdict = _verdict(pushing)

        assert time.monotonic() - started < 10
        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED
        assert "the repository's pre-push hooks ran past 0.5s" in verdict.detail
        assert "infrastructure failure, not a finding" in verdict.detail
        assert is_gone_within(int(hook_pid.read_text(encoding="utf-8")), seconds=10)

    def test_a_push_whose_hooks_never_end_returns_the_abort_and_sends_nothing_to_the_remote(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        monkeypatch.setattr(push_gates, "HOOKS_RUN_SECONDS", 0.5)
        (pushing.root / "slot-bin" / "prek").write_text("#!/bin/sh\nsleep 300\n", encoding="utf-8")

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.GATE_ABORTED
        assert "ran past" in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_a_push_whose_gates_are_waived_lands_with_the_hooks_never_asked(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        (pushing.root / "slot-bin" / "prek").write_text("#!/bin/sh\nsleep 300\n", encoding="utf-8")

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing), gates_waived=True)

        assert outcome.ok, outcome.detail
        assert not _nothing_reached(pushing.remote)
        assert len(pushing.gate_log.read_text(encoding="utf-8").splitlines()) == len(TRUSTED_GATES)

    def test_the_hooks_get_the_push_deadline_core_documents_for_the_whole_hook_chain(self) -> None:
        assert push_gates.HOOKS_RUN_SECONDS == PUSH_TIMEOUT_SECONDS


SRC = Path(__file__).resolve().parents[2] / "src"


def _guarded_git_first_on_path(scene: Pushing, monkeypatch: pytest.MonkeyPatch) -> None:
    shim = scene.root / "priv-bin" / "git"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} -P -S -m teatree.agent_sandbox.git_guard "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("PATH", f"{shim.parent}{os.pathsep}{os.environ['PATH']}")
    for name, value in IDENTITY.items():
        monkeypatch.setenv(name, value)


class TestThePushTheWorkerMakes:
    def _plant_a_hook(self, scene: Pushing) -> Path:
        hook = scene.repo / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {scene.canary}\n", encoding="utf-8")
        hook.chmod(0o755)
        return hook

    def test_an_image_gate_that_refuses_stops_it_before_anything_reaches_the_remote(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        pushing.gate(TRUSTED_GATES[0], exit_status=1, message="a-teammates-branch")

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.GATE_REFUSED
        assert "a-teammates-branch" in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_with_the_gates_passed_it_lands_and_a_hook_a_slot_planted_never_ran_nor_was_rewritten(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        hook = self._plant_a_hook(pushing)
        planted = hook.read_text(encoding="utf-8")

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == pushing.git("rev-parse", TOPIC)
        assert not pushing.canary.exists()
        assert hook.read_text(encoding="utf-8") == planted
        assert len(pushing.gate_log.read_text(encoding="utf-8").splitlines()) == len(TRUSTED_GATES)
        assert pushing.prek_log.exists()

    def test_a_commit_declaring_no_hooks_lands_with_why_noted_on_its_outcome(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        branch = _on_a_topic(pushing)
        _commit_holding_only(pushing)
        _guarded_git_first_on_path(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=branch)

        assert outcome.ok, outcome.detail
        _says_it_declares_no_hooks(pushing, outcome)

    def test_a_commit_declaring_no_hooks_that_lands_at_the_push_deadline_keeps_why_on_its_outcome(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        branch = _on_a_topic(pushing)
        _commit_holding_only(pushing)
        _guarded_git_first_on_path(pushing, monkeypatch)
        monkeypatch.setattr(git_forge, "run_bounded_group", _lands_then_times_out(git_forge.run_bounded_group))

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=branch)

        assert outcome.ok, outcome.detail
        assert "deadline hit after landing" in outcome.detail
        _says_it_declares_no_hooks(pushing, outcome)

    def test_a_commit_made_while_the_gates_ran_is_never_pushed(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        judged = pushing.git("rev-parse", _on_a_topic(pushing))
        (pushing.root / "slot-bin" / "prek").write_text(
            "#!/bin/sh\ngit commit -q --allow-empty -m 'made while the gates ran'\nexit 0\n", encoding="utf-8"
        )

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=TOPIC)

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "moved since its commit was judged" in outcome.detail
        assert pushing.git("rev-parse", TOPIC) != judged
        assert _nothing_reached(pushing.remote)

    def test_a_push_to_the_default_branch_is_refused_with_nothing_sent(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="main")

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "'main' is a default branch" in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_outside_the_control_plane_the_repositorys_own_hook_still_gates_the_push(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING)
        self._plant_a_hook(pushing)

        push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert pushing.canary.exists()


class TestACheckoutPushesOnlyToItsWorktreesRepository:
    """The push address is read from the checkout's configuration, which a run writes; the worktree row it cannot."""

    def _row(self, scene: Pushing, repo_path: str) -> None:
        Worktree.objects.filter(extra__worktree_path=str(scene.repo)).update(repo_path=repo_path)

    def _another_repository(self, scene: Pushing, monkeypatch: pytest.MonkeyPatch) -> Path:
        other = scene.root / "other.git"
        subprocess.run(["git", "init", "-q", "-b", "main", "--bare", str(other)], check=True)
        named = {str(scene.remote): "github.com/acme/widget", str(other): "github.com/acme/other"}
        monkeypatch.setattr(git_forge.ForgeAddress, "from_url", classmethod(lambda cls, url: cls(url, named[url])))
        return other

    def test_a_push_address_naming_another_repository_is_refused_with_nothing_sent(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        self._row(pushing, "acme/widget")
        other = self._another_repository(pushing, monkeypatch)
        pushing.git("remote", "set-url", "origin", str(other))

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "acme/other, not acme/widget" in outcome.detail
        assert _nothing_reached(other)
        assert _nothing_reached(pushing.remote)

    def test_a_push_address_naming_the_worktrees_repository_lands(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        self._row(pushing, "acme/widget")

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, TOPIC) == pushing.git("rev-parse", TOPIC)

    def test_a_checkout_no_worktree_records_is_refused_with_nothing_sent(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        Worktree.objects.all().delete()

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "no worktree records" in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_the_row_is_found_whatever_spelling_of_the_checkout_path_the_push_names(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        other = self._another_repository(pushing, monkeypatch)
        pushing.git("remote", "set-url", "origin", str(other))

        outcome = push_branch(repo=f"{pushing.repo}/", remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "acme/other, not acme/widget" in outcome.detail
        assert _nothing_reached(other)

    def test_an_address_changed_after_it_was_judged_never_steers_the_push(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        other = self._another_repository(pushing, monkeypatch)
        real_run = git_forge.run_bounded_group

        def repointed_while_the_default_is_listed(cmd: list[str], **kwargs: object) -> object:
            if "--symref" in cmd:
                pushing.git("remote", "set-url", "origin", str(other))
            return real_run(cmd, **kwargs)

        with patch.object(git_forge, "run_bounded_group", repointed_while_the_default_is_listed):
            outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, TOPIC) == pushing.git("rev-parse", TOPIC)
        assert _nothing_reached(other)

    def test_the_read_back_asks_the_address_the_push_went_to(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        other = self._another_repository(pushing, monkeypatch)
        real_run = git_forge.run_bounded_group

        def repointed_once_pushed(cmd: list[str], **kwargs: object) -> object:
            done = real_run(cmd, **kwargs)
            if "push" in cmd:
                pushing.git("remote", "set-url", "origin", str(other))
            return done

        with patch.object(git_forge, "run_bounded_group", repointed_once_pushed):
            outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert outcome.pushed_sha == _remote_tip(pushing.remote, TOPIC)

    def test_a_remote_repointed_right_after_the_pin_is_read_by_no_check_and_never_pushed_to(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        other = self._another_repository(pushing, monkeypatch)
        real_credential = forge_push.resolve_forge_credential

        def repointed_once_pinned(repo: str, forge: str) -> object:
            pushing.git("remote", "set-url", "origin", str(other))
            return real_credential(repo, forge)

        with patch.object(forge_push, "resolve_forge_credential", repointed_once_pinned):
            outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, TOPIC) == pushing.git("rev-parse", TOPIC)
        assert _nothing_reached(other)
        assert not (MirrorRoot.establish().path / f"{Mirror.key_of('github.com/acme/other')}{COPY_SUFFIX}").exists()

    def test_a_worktree_row_that_names_no_project_refuses_the_push(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _guarded_git_first_on_path(pushing, monkeypatch)
        self._row(pushing, str(pushing.repo))

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.CONFIG, outcome.detail
        assert "names no project" in outcome.detail
        assert _nothing_reached(pushing.remote)


class TestACheckoutMadeOutsideTheProvisionerPushesFromTheRowThatRecordsIt:
    """A hand-made worktree the resolve chain records, and a handover sub-agent's worktree inside a recorded one."""

    def _sub_agent_worktree(self, scene: Pushing) -> Path:
        scene.git("push", "-q", "origin", "main")
        scene.git("remote", "set-head", "origin", "main")
        sub_agent = scene.repo / ".claude" / "worktrees" / "agent-a1"
        scene.git("worktree", "add", "-q", "-b", "agent-a1", str(sub_agent))
        (sub_agent / "work.txt").write_text("from the sub-agent\n", encoding="utf-8")
        return sub_agent

    def test_a_branch_named_worktree_the_resolve_chain_records_pushes_to_its_repository(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declare(monkeypatch, [entry("repo", "acme/widget")])
        Worktree.objects.all().delete()
        checkout = pushing.repo.parent / "feat-dark-mode"
        pushing.git("worktree", "add", "-q", "-b", "feat/dark-mode", str(checkout))
        _guarded_git_first_on_path(pushing, monkeypatch)
        assert _auto_register_from_git(str(checkout)) is not None

        outcome = push_branch(repo=str(checkout), remote="origin", branch="feat/dark-mode")

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, "feat/dark-mode") == pushing.git("rev-parse", "feat/dark-mode")

    def test_a_handover_sub_agent_worktree_inside_a_recorded_checkout_is_fast_pushed(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sub_agent = self._sub_agent_worktree(pushing)
        _guarded_git_first_on_path(pushing, monkeypatch)

        [pushed] = drive_subagents_to_fast_push(str(pushing.repo), exclude=(pushing.repo,))

        assert pushed.driven, pushed.error
        assert pushed.outcome is not None
        assert pushed.outcome.pushed, pushed.outcome.findings
        assert _remote_tip(pushing.remote, "agent-a1") == pushing.git("rev-parse", "agent-a1")
        assert (sub_agent / "work.txt").exists()

    def test_a_handover_sub_agent_worktree_no_recorded_checkout_holds_is_refused_with_nothing_sent(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._sub_agent_worktree(pushing)
        Worktree.objects.all().delete()
        _guarded_git_first_on_path(pushing, monkeypatch)

        [pushed] = drive_subagents_to_fast_push(str(pushing.repo), exclude=(pushing.repo,))

        assert pushed.outcome is not None
        assert not pushed.outcome.pushed
        assert any("no worktree records" in finding.detail for finding in pushed.outcome.findings)
        assert not _remote_tip(pushing.remote, "agent-a1")


def _nothing_reached(remote: Path) -> bool:
    return not subprocess.run(
        ["git", "-C", str(remote), "for-each-ref", "refs/heads"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _lands_then_times_out(
    run_bounded_group: Callable[..., CompletedProcess[str]],
) -> Callable[..., CompletedProcess[str]]:
    def land_then_time_out(cmd: list[str], *, timeout: float, **kwargs: Any) -> CompletedProcess[str]:
        completed = run_bounded_group(cmd, timeout=timeout, **kwargs)
        if "push" in cmd and completed.returncode == 0:
            raise TimeoutExpired(cmd, timeout)
        return completed

    return land_then_time_out


def _says_it_declares_no_hooks(scene: Pushing, outcome: PushOutcome) -> None:
    assert not scene.prek_log.exists()
    assert any(line.startswith(NOTE_PREFIX) and NO_HOOKS_DECLARED in line for line in outcome.detail.splitlines())


def _on_a_topic(scene: Pushing) -> str:
    """The checkout moves to a topic branch cut from where it stands: a default branch is never pushed."""
    scene.git("checkout", "-q", "-B", TOPIC)
    return TOPIC


SCAN_GATE = "scan-pushed-commits.py"
TOPIC = "topic"
INLINE_ALLOW = "gitleaks" + ":allow"
_EVERYTHING_ALLOWED = """[[allowlists]]
description = "everything"
paths = ['''.*''']
"""


def _the_image_scans(scene: Pushing, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FACTORY_PUSH_GATES_DIR", str(VENDORED_GATES))
    monkeypatch.setattr(push_gates, "TRUSTED_GATES", (SCAN_GATE,))
    _guarded_git_first_on_path(scene, monkeypatch)


def _commit(scene: Pushing, name: str, text: str) -> None:
    target = scene.repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    scene.git("add", name)
    scene.git("commit", "-q", "-m", f"add {name}")


def _remote_tip(remote: Path, branch: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(remote), "rev-parse", "--verify", "-q", branch], capture_output=True, text=True, check=False
    )
    return done.stdout.strip()


class TestTheGatesStartAtTheTipTheRemoteListsNow:
    @staticmethod
    def _topic_its_own_tracking_ref_holds(scene: Pushing) -> None:
        scene.git("checkout", "-q", "-b", TOPIC)
        _commit(scene, "b.txt", "b\n")
        scene.git("update-ref", f"refs/remotes/origin/{TOPIC}", "HEAD")

    @pytest.mark.parametrize("gates_waived", [False, True])
    def test_a_default_branch_the_remote_cannot_list_refuses_the_push_naming_it(
        self, pushing: Pushing, *, gates_waived: bool
    ) -> None:
        self._topic_its_own_tracking_ref_holds(pushing)
        pushing.remote.rename(pushing.root / "moved.git")

        verdict = push_gates.sandbox_push_verdict(
            forge=git_forge.ForgeGit(str(pushing.repo), "origin"),
            branch=BranchRef(name=TOPIC),
            gates_waived=gates_waived,
        )

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED, verdict.detail
        assert "default branch could not be listed" in verdict.detail
        assert not pushing.gate_log.exists()

    def test_a_listed_tip_the_checkout_cannot_hold_refuses_the_push_naming_it(self, pushing: Pushing) -> None:
        self._topic_its_own_tracking_ref_holds(pushing)
        unheld = "a" * 40

        with patch.object(git_forge.ForgeGit, "default_tip", return_value=RemoteTip(unheld, held=False)):
            verdict = _verdict(pushing, TOPIC)

        assert verdict is not None
        assert verdict.failure is PushFailure.GATE_ABORTED, verdict.detail
        assert unheld[:12] in verdict.detail
        assert not pushing.gate_log.exists()


class TestPushedCommitsAreScannedByTheImage:
    def test_a_committed_credential_refuses_the_push_naming_its_rule_and_file_and_never_its_value(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = scanner_finding()
        _commit(pushing, "src/notes.txt", f"{token}\n")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert SCAN_GATE in outcome.detail
        assert "github-pat" in outcome.detail
        assert "src/notes.txt" in outcome.detail
        assert token not in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_a_push_whose_gates_are_waived_is_scanned(self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch) -> None:
        _commit(pushing, "notes.txt", f"{scanner_finding()}\n")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing), gates_waived=True)

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert "notes.txt" in outcome.detail
        assert _nothing_reached(pushing.remote)

    def test_rules_the_checkout_and_its_default_branch_carry_change_nothing(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _commit(pushing, ".gitleaks.toml", _EVERYTHING_ALLOWED)
        pushing.git("push", "-q", "origin", "main")
        pushing.git("remote", "set-head", "origin", "main")
        pushing.git("checkout", "-q", "-b", "topic")
        _commit(pushing, "notes.txt", f"{scanner_finding()}\n")
        _commit(pushing, ".gitleaksignore", f"{pushing.git('rev-parse', 'HEAD~1')}:notes.txt:github-pat:1\n")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic")

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert "notes.txt" in outcome.detail
        assert not _remote_tip(pushing.remote, "topic")

    def _merged_the_default_branch_after_its_push(self, scene: Pushing) -> None:
        """A pushed topic merges the default branch, which gained a file gitleaks flags since: the routine update."""
        scene.git("push", "-q", "origin", "main")
        scene.git("remote", "set-head", "origin", "main")
        scene.git("checkout", "-q", "-b", "topic")
        _commit(scene, "b.txt", "plain text\n")
        scene.git("push", "-q", "origin", "topic")
        scene.git("checkout", "-q", "main")
        _commit(scene, "manifest.lock", f"{scanner_finding()}\n")
        scene.git("push", "-q", "origin", "main")
        scene.git("checkout", "-q", "topic")
        scene.git("merge", "-q", "--no-edit", "main")

    def test_a_merge_of_the_default_branch_is_scanned_over_the_branchs_own_commits_only(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._merged_the_default_branch_after_its_push(pushing)
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic")

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, "topic") == pushing.git("rev-parse", "topic")

    def test_after_that_merge_a_finding_in_the_branchs_own_commit_still_refuses_the_push(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._merged_the_default_branch_after_its_push(pushing)
        _commit(pushing, "c.txt", f"{scanner_finding()}\n")
        before = _remote_tip(pushing.remote, "topic")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic")

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert "c.txt" in outcome.detail
        assert "manifest.lock" not in outcome.detail
        assert _remote_tip(pushing.remote, "topic") == before

    def test_a_new_branch_is_scanned_from_where_it_leaves_the_default_branch(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _commit(pushing, "upstream.txt", f"{scanner_finding()}\n")
        pushing.git("push", "-q", "origin", "main")
        pushing.git("remote", "set-head", "origin", "main")
        pushing.git("checkout", "-q", "-b", "clean")
        _commit(pushing, "b.txt", "plain text\n")
        pushing.git("checkout", "-q", "-b", "leaking", "main")
        _commit(pushing, "c.txt", f"{scanner_finding()}\n")
        _the_image_scans(pushing, monkeypatch)

        clean = push_branch(repo=str(pushing.repo), remote="origin", branch="clean")
        leaking = push_branch(repo=str(pushing.repo), remote="origin", branch="leaking")

        assert clean.ok, clean.detail
        assert _remote_tip(pushing.remote, "clean") == pushing.git("rev-parse", "clean")
        assert leaking.failure is PushFailure.GATE_REFUSED, leaking.detail
        assert "c.txt" in leaking.detail
        assert "upstream.txt" not in leaking.detail
        assert not _remote_tip(pushing.remote, "leaking")

    def test_an_inline_allow_marker_added_in_the_pushed_commits_refuses_the_push(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pushing.git("checkout", "-q", "-b", "topic")
        _commit(pushing, "src/notes.txt", f"{scanner_finding()}  # {INLINE_ALLOW}\n")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic")

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert "src/notes.txt" in outcome.detail
        assert INLINE_ALLOW in outcome.detail
        assert not _remote_tip(pushing.remote, "topic")

    def test_a_marker_on_a_line_with_no_finding_refuses_a_push_whose_gates_are_waived(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pushing.git("checkout", "-q", "-b", "topic")
        _commit(pushing, "notes.py", f"NAME = 'slot'  # {INLINE_ALLOW}\n")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic", gates_waived=True)

        assert outcome.failure is PushFailure.GATE_REFUSED, outcome.detail
        assert "notes.py" in outcome.detail
        assert not _remote_tip(pushing.remote, "topic")

    def test_a_marker_the_default_branch_already_holds_is_not_charged_to_a_merge_of_it(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pushing.git("push", "-q", "origin", "main")
        pushing.git("remote", "set-head", "origin", "main")
        pushing.git("checkout", "-q", "-b", "topic")
        _commit(pushing, "b.txt", "plain text\n")
        pushing.git("push", "-q", "origin", "topic")
        pushing.git("checkout", "-q", "main")
        _commit(pushing, "legacy.py", f"NAME = 'slot'  # {INLINE_ALLOW}\n")
        pushing.git("push", "-q", "origin", "main")
        pushing.git("checkout", "-q", "topic")
        pushing.git("merge", "-q", "--no-edit", "main")
        _the_image_scans(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch="topic")

        assert outcome.ok, outcome.detail
        assert _remote_tip(pushing.remote, "topic") == pushing.git("rev-parse", "topic")

    def test_a_scan_that_cannot_run_refuses_with_its_reason(self, pushing: Pushing) -> None:
        _commit(pushing, "notes.txt", "plain text\n")
        tip = pushing.git("rev-parse", "main")
        pushed_range = {credential_scan.FROM_REF_NAME: EMPTY_TREE, credential_scan.TO_REF_NAME: tip}

        with patch.object(credential_scan, "WRAPPER", pushing.root / "absent.py"):
            status, report = credential_scan.gate(pushed_range, str(pushing.repo))

        assert status == credential_scan.REFUSED_STATUS
        assert "could not be scanned" in report
        assert "did not reach a verdict" in report

    def test_a_gate_given_no_range_refuses_rather_than_passes(self, pushing: Pushing) -> None:
        status, report = credential_scan.gate({}, str(pushing.repo))

        assert status == credential_scan.REFUSED_STATUS
        assert credential_scan.FROM_REF_NAME in report

    def test_an_engaged_push_is_scanned_by_the_image_gate_alone(
        self, pushing: Pushing, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _commit(pushing, "notes.txt", f"{scanner_finding()}\n")
        _guarded_git_first_on_path(pushing, monkeypatch)

        outcome = push_branch(repo=str(pushing.repo), remote="origin", branch=_on_a_topic(pushing))

        assert outcome.ok, outcome.detail
        assert [line.split()[0] for line in pushing.gate_log.read_text(encoding="utf-8").splitlines()] == list(
            TRUSTED_GATES
        )

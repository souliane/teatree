"""The worker's dispatch of one run to a slot: a grant for the run, a snapshot of its checkouts, and options aimed at the slot."""

import asyncio
import itertools
import os
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from django.forms.models import model_to_dict
from django.test import TestCase

from teatree.agent_sandbox import bridge, demand, dispatch, e2e_login, kube_api, run_context, worker_lane
from teatree.agent_sandbox.bridge import BridgeConfig
from teatree.agent_sandbox.env_scope import E2E_LOGIN_ENV, E2E_LOGIN_SETTING, NOT_HANDED_SETTING, scoped_env
from teatree.agent_sandbox.grants import token_hash
from teatree.agent_sandbox.home import seed_home
from teatree.agent_sandbox.placement import SESSION_SETTING, TIMED_OUT_STATUS, NoIdleSlotError
from teatree.agent_sandbox.refusals import RefusalJournal
from teatree.agents.harness import ClaudeSdkHarness, PydanticAiHarness
from teatree.agents.runner_interruption import CeilingSalvage
from teatree.agents.runner_outcomes import record_outcome
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_usage import DispatchProvenance
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    DeferredQuestion,
    EscalationRequest,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
)
from teatree.deploy_layout import IMAGE_SRC_DIR, LAUNCHER_DIRECTORY
from teatree.deploy_roles import ROLE_SETTING
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal, ForgeWrite, RunGrantDelivery
from teatree.seam_default.runtime_facet import AgentSandbox
from tests._control_plane import CONTROL_PLANE, enter_control_plane, measured_places
from tests._e2e_suite_kit import suite_forge

OVERLAY = "t3-teatree"
LAUNCHERS = f"{IMAGE_SRC_DIR}/{LAUNCHER_DIRECTORY}"


class AgentDiedError(RuntimeError):
    pass


def _sandbox_environment(root: Path, slots: Path) -> dict[str, str]:
    return {
        **CONTROL_PLANE,
        "FACTORY_AGENT_BRIDGE_DIR": str(root / "bridge"),
        dispatch.RUNS_DIR_SETTING: str(root / "runs"),
        "FACTORY_AGENT_RUN_SOCKETS_DIR": str(slots),
        "FACTORY_SRC_DIR": "/src",
        "FACTORY_AGENT_WORKSPACES_ROOT": str(root),
    }


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="dsp") as scratch:
        root = Path(scratch)
        measured_places(monkeypatch, 1)
        for name, value in _sandbox_environment(root, root / "slots").items():
            monkeypatch.setenv(name, value)
        yield root
    bridge.stop_serving()


def _task(phase: str, checkout: Path, *, issue_url: str = "https://example.test/work_items/535") -> Task:
    ticket = Ticket.objects.create(overlay=OVERLAY, issue_url=issue_url)
    Worktree.objects.create(
        ticket=ticket,
        overlay=OVERLAY,
        repo_path="example-factory",
        branch="535",
        extra={"worktree_path": str(checkout)},
    )
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


RESUMED_SESSION = "5b2d90b1-69e5-4f2a-8b54-3a8f2c7d0e21"
ISSUED_SESSION = "6c3e01c2-70f6-4a3b-9c65-4b9a3d8e1f32"


def _options() -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        env={"ANTHROPIC_API_KEY": "k"},
        mcp_servers={"teatree": {"type": "stdio", "command": "t3", "args": ["mcp", "serve", "--read-only"]}},
    )


def _teatree_server(options: ClaudeAgentOptions) -> dict[str, object]:
    return cast("dict[str, dict[str, object]]", options.mcp_servers)["teatree"]


class TestAgentSandboxDispatch:
    @pytest.mark.django_db
    @pytest.mark.parametrize("registered", [False, True])
    def test_a_review_checkouts_missing_child_grant_uses_the_bounded_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, registered: bool
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))
        checkout = tmp_path / "disposable-review" / "head"
        checkout.mkdir(parents=True)
        task = _task("reviewing", checkout)
        if not registered:
            task.ticket.worktrees.all().delete()
        assert task.ticket.worktrees.exists() is registered
        journal = RefusalJournal(tmp_path / "bridge")
        attempts = []

        for number in range(3):
            run = dispatch.RunScope(f"review-run-{number}", tmp_path / "context.json")
            RunGrantDelivery.objects.record_minted(task, token_hash(run.token))
            with run.entered():
                options = dispatch.sandboxed_options(ClaudeAgentOptions(cwd=str(checkout)))
                journal.record(token_hash="", kind="t3", cwd=str(options.cwd), reason="no run grant")
                attempt = dispatch.run_without_grant(task, usage=None)
            attempts.append(attempt)

        assert attempts[0] is not None
        assert attempts[0].error.startswith(LIMIT_PARKED_PREFIX)
        assert attempts[1:] == [None, None]
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not task.grant_deliveries.filter(outcome__in=RunGrantDelivery.DEFECTS).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("reported_checkout", ["own", "other"])
    def test_a_tokenless_directory_hint_never_fails_either_tickets_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reported_checkout: str
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))
        tasks = {
            name: _task("coding", tmp_path / name, issue_url=f"https://example.test/work_items/{number}")
            for number, name in enumerate(("own", "other"), start=1)
        }
        for number in range(3):
            for name, task in tasks.items():
                with dispatch.RunScope(f"{name}-{number}", tmp_path / "context.json").entered():
                    RefusalJournal(tmp_path / "bridge").record(
                        token_hash="", kind="t3", cwd=str(tmp_path / reported_checkout), reason="no run grant"
                    )
                    attempt = dispatch.run_without_grant(task, usage=None)
                if name != reported_checkout or number > 0:
                    assert attempt is None
                else:
                    assert attempt is not None
                    assert attempt.error.startswith(LIMIT_PARKED_PREFIX)
                task.refresh_from_db()
                assert task.status != Task.Status.FAILED
                assert not task.grant_deliveries.filter(outcome__in=RunGrantDelivery.DEFECTS).exists()

    @pytest.mark.django_db
    @pytest.mark.parametrize("phase", ["architectural_review", "triage"])
    def test_a_main_clone_directory_does_not_supply_a_tokenless_retry_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))
        main_clone = tmp_path / "main-clone"
        (main_clone / ".git").mkdir(parents=True)
        task = _task(phase, tmp_path / "registered-checkout")
        with dispatch.RunScope("main-clone-run", tmp_path / "context.json").entered():
            dispatch.sandboxed_options(ClaudeAgentOptions(cwd=str(main_clone)))
            RefusalJournal(tmp_path / "bridge").record(
                token_hash="", kind="t3", cwd=str(main_clone), reason="no run grant"
            )
            assert dispatch.run_without_grant(task, usage=None) is None

    @pytest.mark.django_db
    def test_a_matching_token_still_uses_the_grant_loss_retry_and_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))
        task = _task("coding", tmp_path / "checkout")
        attempts = []
        for number in range(2):
            run = dispatch.RunScope(f"matched-{number}", tmp_path / "context.json")
            with run.entered():
                RefusalJournal(tmp_path / "bridge").record(
                    token_hash=token_hash(run.token), kind="t3", cwd=str(tmp_path / "elsewhere"), reason="expired"
                )
                attempts.append(dispatch.run_without_grant(task, usage=None))
        assert all(attempt is not None for attempt in attempts)
        assert attempts[0].error.startswith(LIMIT_PARKED_PREFIX)
        assert attempts[1].error.startswith("bridge_grant_missing:")
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    @pytest.mark.django_db
    @pytest.mark.parametrize("is_error", [False, True])
    def test_a_tokenless_retry_is_followed_by_the_runs_normal_recorded_outcome(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, is_error: bool
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))
        checkout = tmp_path / "checkout"
        task = _task("retro", checkout)
        task.ticket.worktrees.all().delete()
        text = "the run returned its normal result"
        outcome = HarnessOutcome(
            agent_text=text,
            result_message=ResultMessage(
                subtype="error_during_execution" if is_error else "success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=is_error,
                num_turns=1,
                session_id="normal-outcome",
                result=text,
            ),
            stuck_reason=None,
        )
        attempts = []
        for number in range(2):
            with dispatch.RunScope(f"normal-{number}", tmp_path / "context.json").entered():
                dispatch.sandboxed_options(ClaudeAgentOptions(cwd=str(checkout)))
                RefusalJournal(tmp_path / "bridge").record(
                    token_hash="", kind="t3", cwd=str(checkout), reason="no run grant"
                )
                attempts.append(
                    record_outcome(
                        task,
                        outcome,
                        ClaudeSdkHarness(),
                        CeilingSalvage(phase="retro", lane="", provenance=DispatchProvenance()),
                    )
                )
        assert attempts[0].error.startswith(LIMIT_PARKED_PREFIX)
        assert not attempts[1].error.startswith("bridge_grant_missing:")
        task.refresh_from_db()
        if is_error:
            assert task.status == Task.Status.FAILED
            assert text in attempts[1].error
        else:
            assert task.status == Task.Status.COMPLETED
            assert attempts[1].result["summary"] == text


class TestTheRunsScope(TestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, sandbox: Path) -> None:
        self.root = sandbox

    def test_inside_it_a_grant_and_a_snapshot_exist_and_outside_it_neither_does(self) -> None:
        checkout = self.root / "workspaces" / "535"
        checkout.mkdir(parents=True)
        task = _task("coding", checkout)

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)
            assert grant is not None
            assert grant.task_id == task.pk
            assert grant.mcp_flags == (
                "--withhold-write",
                "slack_delete",
                "--withhold-write",
                "slack_edit",
                "--withhold-write",
                "slack_unreact",
            )
            assert run.context_path.is_file()
            snapshot = run_context.load(run.context_path)
            assert [wt.worktree_path for wt in snapshot.worktrees] == [str(checkout)]
            snapshot_path = run.context_path
            token = run.token

        assert dispatch.RunScope.current() is None
        assert BridgeConfig.from_env(os.environ).grants.lookup(token) is None
        assert not snapshot_path.exists()

    def test_the_grant_names_every_way_the_cli_accepts_the_runs_ticket_so_a_bound_command_can_tell_whose_it_is(
        self,
    ) -> None:
        task = _task("coding", self.root)
        ticket = Ticket.objects.get(pk=task.ticket.pk)

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)

        assert grant is not None
        assert "535" in grant.ticket_refs
        assert set(grant.ticket_refs) == {
            str(ticket.pk),
            ticket.issue_number,
            ticket.issue_url,
            ticket.repo_namespaced_key,
        } - {""}

    def test_the_grant_pins_the_overlay_of_the_runs_ticket_so_the_workers_mcp_child_need_not_guess_among_several(
        self,
    ) -> None:
        task = _task("coding", self.root)

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)

        assert grant is not None
        assert dict(grant.env) == {"T3_OVERLAY_NAME": OVERLAY}

    def _grant_env_for_ticket_overlay(self, overlay: str) -> dict[str, str]:
        task = _task("coding", self.root)
        Ticket.objects.filter(pk=task.ticket.pk).update(overlay=overlay)
        task.ticket.refresh_from_db()

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)

        assert grant is not None
        return dict(grant.env)

    def test_a_ticket_with_a_blank_overlay_pins_nothing(self) -> None:
        assert self._grant_env_for_ticket_overlay("") == {}

    def test_a_ticket_whose_overlay_is_not_registered_pins_nothing(self) -> None:
        assert self._grant_env_for_ticket_overlay("an-overlay-nobody-registered") == {}

    def test_a_phase_that_may_not_write_gets_a_read_only_grant(self) -> None:
        task = _task("reviewing", self.root)

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)

        assert grant is not None
        assert "--read-only" in grant.mcp_flags

    def _coordinating_grant_flags(self, asker_level: str) -> tuple[str, ...]:
        task = _task("coordinating", self.root)
        task.merge_slack_origin(asker_level=asker_level)

        with dispatch.sandbox_run(task):
            run = dispatch.RunScope.current()
            assert run is not None
            grant = BridgeConfig.from_env(os.environ).grants.lookup(run.token)

        assert grant is not None
        return tuple(grant.mcp_flags)

    def test_an_admins_coordinating_run_gets_the_full_server(self) -> None:
        assert self._coordinating_grant_flags("admin") == ()

    def test_a_colleagues_coordinating_run_gets_a_read_only_server(self) -> None:
        assert "--read-only" in self._coordinating_grant_flags("colleague")

    def test_the_scope_starts_the_bridge_the_slot_will_reach(self) -> None:
        task = _task("coding", self.root)

        with dispatch.sandbox_run(task):
            assert (self.root / "bridge" / "bridge.sock").exists()

    def test_the_scope_is_closed_when_the_run_raises(self) -> None:
        task = _task("coding", self.root)
        seen: list[str] = []

        def run_and_die() -> None:
            with dispatch.sandbox_run(task):
                run = dispatch.RunScope.current()
                assert run is not None
                seen.append(run.token)
                raise AgentDiedError

        with pytest.raises(AgentDiedError):
            run_and_die()

        assert dispatch.RunScope.current() is None
        assert BridgeConfig.from_env(os.environ).grants.lookup(seen[0]) is None


PROJECT = "example-group/tooling/example-factory"
_ISSUE_NUMBERS = itertools.count(900)


def _issue_url() -> str:
    return f"https://gitlab.com/{PROJECT}/-/work_items/{next(_ISSUE_NUMBERS)}"


FACTORY_TOKEN = "factory-token-canary"
HOOK_REPO_URL = "https://gitlab.com/example-group/hook-repo.git"


def _slot_git_password(env: dict[str, str], home: Path, url: str) -> str:
    home.mkdir()
    seed_home(home / "no-templates", home)
    slot = {**scoped_env(env), "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    filled = subprocess.run(
        ["git", "credential", "fill"],
        input=f"url={url}\n\n",
        env={**slot, "PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    return next(
        (line.removeprefix("password=") for line in filled.stdout.splitlines() if line.startswith("password=")), ""
    )


class TestAForgeTokenNeverReachesARun(TestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = sandbox
        self.monkeypatch = monkeypatch

    def test_a_run_carries_no_forge_token_into_the_slot(self) -> None:
        task = _task("coding", self.root, issue_url="https://gitlab.com/example-group/tracker/-/work_items/29")
        stored = SimpleNamespace(token=FACTORY_TOKEN)
        with (
            patch("teatree.seam_default.credentials.resolve_named_overlay_token", return_value=stored),
            dispatch.sandbox_run(task),
        ):
            env = dict(dispatch.sandboxed_options(_options()).env)

        assert FACTORY_TOKEN not in str(env)
        assert FACTORY_TOKEN not in str(scoped_env(env))
        assert "GITLAB_TOKEN" not in scoped_env(env)
        assert _slot_git_password(env, self.root / "slot-home", HOOK_REPO_URL) == ""

    def test_the_token_stays_out_of_the_mcp_servers_environment_and_out_of_the_scopes_repr(self) -> None:
        task = _task("coding", self.root, issue_url=_issue_url())
        options = _options()

        with (
            patch(
                "teatree.seam_default.credentials.resolve_named_overlay_token",
                return_value=SimpleNamespace(token=FACTORY_TOKEN),
            ),
            dispatch.sandbox_run(task),
        ):
            dispatch.bridged_mcp(options)
            run = dispatch.RunScope.current()

        assert FACTORY_TOKEN not in str(options.mcp_servers)
        assert FACTORY_TOKEN not in repr(run)


FRONTEND = "example-group/example-client"
FRONTEND_TOKEN = "read-token-canary-for-the-frontend"
TRACKER_ISSUE = "https://gitlab.com/example-group/tracker/-/work_items/80"


E2E_LOGIN = "tenant-login-canary-for-the-e2e-account"


def _missing_entry(entry: str) -> str:
    msg = f"pass entry {entry} is missing"
    raise RuntimeError(msg)


class TestTheTenantLoginAnE2eRunGets(TestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = sandbox
        self.monkeypatch = monkeypatch

    def _env_the_run_starts_with(self, phase: str) -> dict[str, str]:
        task = _task(phase, self.root, issue_url=_issue_url())
        self.monkeypatch.setattr(e2e_login, "pass_required", lambda _entry: E2E_LOGIN)
        with suite_forge(), dispatch.sandbox_run(task):
            return dict(dispatch.sandboxed_options(_options()).env)

    def test_an_e2e_run_gets_the_login_under_the_name_the_specs_read(self) -> None:
        env = self._env_the_run_starts_with("e2e")

        assert env[E2E_LOGIN_SETTING] == E2E_LOGIN
        assert scoped_env(env)[E2E_LOGIN_ENV] == E2E_LOGIN

    def test_every_phase_receives_the_same_login(self) -> None:
        for phase in ("coding", "testing", "reviewing", "e2e_reviewing", "shipping", "coordinating"):
            with self.subTest(phase=phase):
                assert self._env_the_run_starts_with(phase)[E2E_LOGIN_SETTING] == E2E_LOGIN

    def test_a_run_that_signs_in_nowhere_starts_without_a_login_the_store_lacks(self) -> None:
        task = _task("coding", self.root, issue_url=_issue_url())
        self.monkeypatch.setattr(e2e_login, "pass_required", _missing_entry)

        with dispatch.sandbox_run(task):
            assert dispatch.GrantWithheld.current() is None
            assert E2E_LOGIN_SETTING not in dispatch.sandboxed_options(_options()).env

    def test_a_login_the_run_is_not_handed_is_named_in_its_environment_and_its_attempt_result(self) -> None:
        E2eLoginRefusal.objects.refuse(
            entry=e2e_login.E2E_LOGIN_ENTRY,
            customer="tenanta",
            account="a-user",
            value_fingerprint=fingerprint(E2E_LOGIN),
            ticket_pk=1,
        )
        task = _task("coding", self.root, issue_url=_issue_url())
        self.monkeypatch.setattr(e2e_login, "pass_required", lambda _entry: E2E_LOGIN)

        attempts: list[TaskAttempt] = []
        with suite_forge(), dispatch.sandbox_run(task, attempt_of_run=lambda: attempts[0]):
            env = dict(dispatch.sandboxed_options(_options()).env)
            attempts.append(TaskAttempt.objects.create(task=task))
        [attempt] = attempts

        assert env[NOT_HANDED_SETTING] == e2e_login.E2E_LOGIN_ENTRY
        assert E2E_LOGIN_SETTING not in env
        assert TaskAttempt.objects.get(pk=attempt.pk).result["logins_not_handed"] == [e2e_login.E2E_LOGIN_ENTRY]

    def test_the_grant_is_written_to_the_ledger_by_fingerprint_and_never_with_the_login(self) -> None:
        self._env_the_run_starts_with("e2e")

        [row] = ForgeWrite.objects.filter(
            kind="capability_grant", identity_kind="test_login", account=e2e_login.E2E_LOGIN_ENTRY
        )
        assert row.fingerprint == fingerprint(E2E_LOGIN)
        assert row.project_path == PROJECT
        assert E2E_LOGIN not in str(model_to_dict(row))

    def test_a_factory_only_run_does_not_require_a_product_login_or_read_a_customer(self) -> None:
        task = _task("e2e", self.root, issue_url=_issue_url())
        task.ticket.repos = ["example-factory"]
        task.ticket.save(update_fields=["repos"])
        self.monkeypatch.setattr(e2e_login, "pass_required", _missing_entry)

        with dispatch.sandbox_run(task):
            assert dispatch.GrantWithheld.current() is None
            run = dispatch.RunScope.current()
            assert run is not None
            assert run.e2e_tenant == ""
            assert E2E_LOGIN_SETTING not in dispatch.sandboxed_options(_options()).env

        assert DeferredQuestion.objects.count() == 0
        assert EscalationRequest.objects.count() == 0


class TestTheScopeOutsideTheControlPlane:
    def test_it_does_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)
        monkeypatch.setenv("FACTORY_AGENT_BRIDGE_DIR", str(tmp_path / "bridge"))

        with dispatch.sandbox_run(Task()):
            assert dispatch.RunScope.current() is None

        assert not (tmp_path / "bridge").exists()


class TestARunThatReachesCapacityPark(TestCase):
    @pytest.fixture(autouse=True)
    def _sandbox(self, sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = sandbox
        self.monkeypatch = monkeypatch

    @staticmethod
    def _capacity_park(task: Task, harness: ClaudeSdkHarness | PydanticAiHarness) -> TaskAttempt | None:
        with dispatch.sandbox_run(task):
            return dispatch.capacity_park(task, harness)

    def test_with_the_seat_already_promised_by_the_claim_the_run_goes_ahead_without_waiting_for_a_slot(self) -> None:
        task = _task("coding", self.root)

        assert self._capacity_park(task, ClaudeSdkHarness()) is None

        task.refresh_from_db()
        assert task.not_before is None
        assert TaskAttempt.objects.filter(task=task).count() == 0

    def test_a_lane_that_runs_in_the_worker_is_admitted_once_its_seat_is_promised_and_uses_no_bridge_grant(
        self,
    ) -> None:
        task = _task("coding", self.root)
        assert dispatch.SlotSeats.promise(f"task:{task.pk}", lease_seconds=3600)
        self.monkeypatch.setattr(dispatch, "_grant_problem", lambda: ("no", "the grant is the bridge's"))

        assert self._capacity_park(task, PydanticAiHarness()) is None

        assert TaskAttempt.objects.filter(task=task).count() == 0

    def test_a_run_with_no_seat_is_parked_with_a_named_reason_and_never_runs_unseated(self) -> None:
        task = _task("coding", self.root)

        attempt = self._capacity_park(task, PydanticAiHarness())

        assert attempt is not None
        assert worker_lane.NO_SEAT in attempt.error
        task.refresh_from_db()
        assert task.not_before is not None

    def test_a_seated_task_is_given_a_shell_on_its_seat_and_an_unseated_ones_refuses_every_command(self) -> None:
        seated, unseated = (
            _task("coding", self.root),
            _task("coding", self.root, issue_url="https://example.test/work_items/9"),
        )
        assert dispatch.SlotSeats.promise(f"task:{seated.pk}", lease_seconds=3600)

        assert isinstance(AgentSandbox.isolated_shell(seated.pk), worker_lane.SlotShell)
        refusing = AgentSandbox.isolated_shell(unseated.pk)
        assert refusing is not None
        with pytest.raises(NoIdleSlotError, match=worker_lane.NO_SEAT):
            asyncio.run(refusing.run("true", cwd=Path("/work"), env={}, seconds=1))

    def test_a_task_whose_grant_was_withheld_still_gets_its_shell_by_its_seat(self) -> None:
        task = _task("coding", self.root)
        assert dispatch.SlotSeats.promise(f"task:{task.pk}", lease_seconds=3600)

        with dispatch.GrantWithheld("no login", deferred=False).entered():
            assert isinstance(dispatch.isolated_shell(task.pk), worker_lane.SlotShell)

    def test_an_e2e_run_on_that_lane_fails_its_attempt_instead_of_moving_to_the_cli_lane(self) -> None:
        task = _task("e2e", self.root)

        attempt = self._capacity_park(task, PydanticAiHarness())

        assert attempt is not None
        assert attempt.error == worker_lane.E2E_REFUSED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_outside_the_control_plane_nothing_is_awaited(self) -> None:
        task = _task("coding", self.root)
        self.monkeypatch.delenv(ROLE_SETTING)

        assert self._capacity_park(task, ClaudeSdkHarness()) is None


class TestTheOptionsAimedAtTheSlot:
    def test_nothing_changes_outside_the_control_plane(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)
        options = _options()

        assert dispatch.sandboxed_options(options) is options
        dispatch.bridged_mcp(options)

        assert options.cli_path is None
        assert _teatree_server(options)["command"] == "t3"

    def test_the_cli_and_the_runs_grant_point_at_the_slot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_SRC_DIR", "/src")
        monkeypatch.setattr(kube_api.socket, "gethostname", lambda: "worker-pod")
        with dispatch.RunScope("tok", tmp_path / "run_context.json").entered():
            options = dispatch.sandboxed_options(_options())

        assert options.cli_path == f"{LAUNCHERS}/claude-sandboxed"
        assert options.env == {
            "ANTHROPIC_API_KEY": "k",
            "FACTORY_AGENT_RUN_TOKEN": "tok",
            "FACTORY_AGENT_RUN_CONTEXT": str(tmp_path / "run_context.json"),
            "FACTORY_AGENT_BRIDGE_DIR": str(BridgeConfig.from_env(os.environ).directory),
            "FACTORY_AGENT_INSTANCE": "vm-box",
            "FACTORY_AGENT_WORKER_POD": "worker-pod",
        }

    def test_the_pod_is_named_the_conversation_the_options_carry_and_a_turn_carrying_none_its_run_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        resumed = dispatch.sandboxed_options(ClaudeAgentOptions(resume=RESUMED_SESSION))
        issued = dispatch.sandboxed_options(ClaudeAgentOptions(session_id=ISSUED_SESSION))
        unnamed = dispatch.sandboxed_options(_options())

        assert (resumed.env[SESSION_SETTING], issued.env[SESSION_SETTING]) == (RESUMED_SESSION, ISSUED_SESSION)
        assert (unnamed.session_id, SESSION_SETTING in unnamed.env) == (None, False)
        assert SESSION_SETTING not in scoped_env(issued.env)

    def test_the_options_it_was_given_are_left_as_they_were(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        given = _options()

        with dispatch.RunScope("tok", tmp_path / "run_context.json").entered():
            dispatch.sandboxed_options(given)

        assert (given.cli_path, given.session_id) == (None, None)
        assert given.env == {"ANTHROPIC_API_KEY": "k"}

    def test_a_demanded_sandbox_with_no_run_scope_still_aims_the_cli_but_grants_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_SRC_DIR", "/src")

        options = dispatch.sandboxed_options(_options())

        assert options.cli_path == f"{LAUNCHERS}/claude-sandboxed"
        assert "FACTORY_AGENT_RUN_TOKEN" not in options.env


class TestTheMcpServerTheSlotReaches:
    def test_the_teatree_server_becomes_the_bridge_command_carrying_the_grant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv("FACTORY_SRC_DIR", "/src")
        options = _options()

        with dispatch.RunScope("tok", tmp_path / "run_context.json").entered():
            dispatch.bridged_mcp(options)

        assert _teatree_server(options) == {
            "type": "stdio",
            "command": f"{LAUNCHERS}/mcp-bridge",
            "args": [],
            "env": {
                "FACTORY_AGENT_RUN_TOKEN": "tok",
                "FACTORY_AGENT_RUN_CONTEXT": str(tmp_path / "run_context.json"),
                "FACTORY_AGENT_BRIDGE_DIR": str(BridgeConfig.from_env(os.environ).directory),
            },
        }

    def test_a_run_that_wires_no_teatree_server_gets_none_added(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        options = ClaudeAgentOptions()

        with dispatch.RunScope("tok", tmp_path / "run_context.json").entered():
            dispatch.bridged_mcp(options)

        assert options.mcp_servers == {}

    def test_outside_a_run_scope_the_server_is_left_alone_because_there_is_no_grant_to_carry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        options = _options()

        dispatch.bridged_mcp(options)

        assert _teatree_server(options)["command"] == "t3"


class TestWhereTheRunsFilesGo:
    def test_the_prompt_and_the_handoff_live_where_the_slot_can_read_them_when_the_sandbox_is_demanded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(dispatch.RUNS_DIR_SETTING, str(tmp_path / "runs"))

        assert dispatch.SandboxPaths.prompt_scratch() == str(tmp_path / "runs")
        assert (tmp_path / "runs").is_dir()
        assert dispatch.SandboxPaths.handoff_store(tmp_path / "data" / "handoff") == tmp_path / "runs" / "handoff"
        assert (tmp_path / "runs" / "handoff").is_dir()

    def test_outside_the_control_plane_both_stay_where_they_were_given(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)

        assert dispatch.SandboxPaths.prompt_scratch() is None
        assert dispatch.SandboxPaths.handoff_store(tmp_path / "data" / "handoff") == tmp_path / "data" / "handoff"


class TestTheSandboxTheCorePatchesCall:
    def test_it_answers_the_slot_paths_from_the_sandbox_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(dispatch.RUNS_DIR_SETTING, str(tmp_path / "runs"))
        monkeypatch.setenv("FACTORY_SRC_DIR", "/src")

        assert AgentSandbox.prompt_scratch() == str(tmp_path / "runs")
        assert AgentSandbox.handoff_store(tmp_path / "data") == tmp_path / "runs" / "handoff"


SHELL_COMMANDS = [
    "cat '/var/lib/teatree/control-db/db.sqlite3'",
    'dir=/run/factory-agent-trust; cat "$dir"/*',
    "ln -s /run/factory-agent-trust here && cat here/worker.pub",
    "python -c \"print(open('/var/lib/teatree/control-db/db.sqlite3').read())\"",
    "t3 teatree db query 'select 1'",
]


class TestTheShellOfARunThatExecutesInTheWorker:
    def test_a_host_has_no_isolated_shell(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)

        assert dispatch.isolated_shell(1) is None

    def test_a_run_with_no_task_has_a_shell_that_refuses_every_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        shell = dispatch.isolated_shell(None)

        assert shell is not None
        with pytest.raises(NoIdleSlotError, match=worker_lane.NO_SEAT):
            asyncio.run(shell.run("true", cwd=Path("/work"), env={}, seconds=1))

    @pytest.mark.parametrize("command", SHELL_COMMANDS)
    def test_a_command_reaches_the_slot_whole_whatever_it_names(self, command: str) -> None:
        asked: list[tuple[list[str], dict[str, str]]] = []

        def capture(argv: list[str], *, cwd: Path, limits: object, env: dict[str, str]) -> tuple[int, str]:
            del cwd, limits
            asked.append((argv, env))
            return 0, "the slot answered"

        shell = worker_lane.SlotShell(capture)

        status, output = asyncio.run(
            shell.run(command, cwd=Path("/work"), env={"AWS_SECRET_ACCESS_KEY": "x"}, seconds=5)
        )

        assert (status, output) == (0, "the slot answered")
        assert asked == [(["shell", "-c", command], {})]

    def test_a_command_past_its_seconds_is_reported_as_a_timeout(self) -> None:
        shell = worker_lane.SlotShell(lambda *_args, **_kwargs: (TIMED_OUT_STATUS, ""))

        with pytest.raises(TimeoutError):
            asyncio.run(shell.run("sleep 99", cwd=Path("/work"), env={}, seconds=1))


class TestWhetherAPhasedRunHasAnIsolatedSlot:
    def test_a_host_and_a_tool_less_run_need_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(ROLE_SETTING, raising=False)
        assert dispatch.isolation_refusal("coding") is None

        enter_control_plane(monkeypatch)
        assert dispatch.isolation_refusal(None) is None

    @pytest.mark.django_db
    def test_a_phased_run_with_no_idle_slot_is_refused_with_a_named_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(demand.RUN_SOCKETS_DIR_SETTING, str(tmp_path))

        measured_places(monkeypatch, 1)
        assert dispatch.isolation_refusal("coding") is None
        assert dispatch.SlotSeats.promise("hold:active", lease_seconds=600)
        assert dispatch.isolation_refusal("coding") == worker_lane.NO_ISOLATED_SLOT
        assert AgentSandbox.isolation_refusal("coding") == worker_lane.NO_ISOLATED_SLOT

    def test_a_coordinating_run_is_never_refused_for_room_since_it_always_has_its_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(demand.RUN_SOCKETS_DIR_SETTING, str(tmp_path))

        assert dispatch.isolation_refusal(COORDINATING_PHASE) is None

    def test_a_phased_run_whose_file_tools_cannot_avoid_links_is_refused_with_a_named_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        monkeypatch.setenv(demand.RUN_SOCKETS_DIR_SETTING, str(tmp_path))

        with patch.object(dispatch, "file_tools_confined", return_value=False):
            assert dispatch.isolation_refusal("coding") == worker_lane.NO_CONFINED_FILE_TOOLS
            assert dispatch.isolation_refusal(None) is None

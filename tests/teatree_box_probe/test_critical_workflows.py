"""The verify stage of init: a broken workflow raises one admin card and alert per release and never fails init."""

import tempfile
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.boot.fleet_split import force_off_reason
from teatree.box_probe import critical_workflows, on_behalf_probe
from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.critical_workflows import CARD_PREFIX, CRITICAL_WORKFLOWS, critical_workflow_rows
from teatree.core import notify
from teatree.core.mode_resolution import set_mode_override
from teatree.core.modelkit.owner_card_classes import OWNER_CARD_KINDS, CardClass
from teatree.core.models import ConfigSetting, DeferredQuestion, Loop, LoopState, LoopStatus
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.loops.registry import iter_loops
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.ops.models import Operator, UserSecret
from teatree.owner_asks.owner_ask_settings import COORDINATOR_WATCH_ENABLED
from tests._admin_channel_kit import ADMIN_CHANNEL

OVERLAY = "t3-teatree"
RELEASE = "a" * 32
NEXT_RELEASE = "b" * 32
ADMIN = "U0OWNER"


def verify(env: dict[str, str] | None = None, *, release: str = RELEASE) -> str:
    """The init log of one verify stage; an exit here fails the test, as it would fail init."""
    err = StringIO()
    with patch.dict("os.environ", env or {}):
        call_command(
            "boot_converge",
            "verify",
            "--release",
            release,
            "--overlay-name",
            OVERLAY,
            "--slack-token-ref",
            "host-factory/slack",
            stdout=StringIO(),
            stderr=err,
        )
    return err.getvalue()


def card_markers() -> list[str]:
    cards = DeferredQuestion.objects.filter(dedupe_marker__startswith=CARD_PREFIX).order_by("pk")
    return list(cards.values_list("dedupe_marker", flat=True))


def states() -> dict[str, State]:
    return {row.check.removeprefix(critical_workflows.CHECK_PREFIX): row.state for row in critical_workflow_rows()}


def hold_off(loop: str, reason: str) -> None:
    Loop.objects.filter(name=loop).update(enabled=False, override_reason=reason)


def break_intake() -> None:
    Loop.objects.filter(name="issue_implementer").delete()


def mount_logins(directory: Path, *secret_ids: str) -> dict[str, str]:
    for secret_id in secret_ids:
        (directory / secret_id).write_text("x\n", encoding="utf-8")
    return {"FACTORY_SECRET_DIR": str(directory)}


class TestTheVerifyStage(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        self.slack = MagicMock(user_id=ADMIN)
        self.slack.post_message.return_value = {"ok": True, "ts": "1800000000.000001"}
        self.slack.get_permalink.return_value = ""
        self.enterContext(patch.object(notify, "messaging_from_overlay", return_value=self.slack))

    def posts(self) -> list[tuple[str, str]]:
        return [(sent.kwargs["channel"], sent.kwargs["text"]) for sent in self.slack.post_message.call_args_list]

    def test_an_empty_box_boots_with_warnings_and_tells_nobody(self) -> None:
        err = verify()

        assert "step=critical-workflows" not in err
        assert set(states().values()) <= {State.OK, State.WARN}
        assert {row.check for row in critical_workflow_rows()} == {
            f"{critical_workflows.CHECK_PREFIX}{workflow.id}" for workflow in CRITICAL_WORKFLOWS
        }
        assert card_markers() == []
        assert self.posts() == []

    def test_a_broken_workflow_raises_one_card_and_one_alert_naming_the_workflow_and_the_cause(self) -> None:
        break_intake()

        err = verify()

        broken = [line for line in err.splitlines() if "WARN step=critical-workflows" in line]
        assert [line.split()[3] for line in broken] == ["critical:intake:"]
        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]
        [(channel, alert)] = self.posts()
        assert channel == ADMIN_CHANNEL

        drain_unmirrored_deferred_questions(user_id=ADMIN, backend=self.slack)

        [_, (card_channel, card)] = self.posts()
        assert card_channel == ADMIN_CHANNEL
        for told in (alert, card):
            assert "assigned tickets are taken in" in told
            assert "no issue_implementer loop is registered" in told
            assert "review requests and reminders" not in told

    def test_a_loop_the_deploy_holds_off_is_recorded_and_raises_no_card(self) -> None:
        hold_off("review", force_off_reason("review"))

        err = verify()

        assert states()["on-behalf"] is State.WARN
        assert states()["review-requests"] is State.WARN
        assert "critical:review-requests\twarn\treview requests and reminders: held on purpose" in err
        assert card_markers() == []
        assert self.posts() == []

    def test_a_preset_that_holds_every_loop_records_the_state_and_raises_no_card(self) -> None:
        set_mode_override("off", reason="the deploy is held on purpose")
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {COORDINATOR_WATCH_ENABLED: False}})

        verify()

        assert states()["coordinator-watch"] is State.WARN
        assert set(states().values()) <= {State.OK, State.WARN}
        assert card_markers() == []
        assert self.posts() == []

    def test_a_workflow_with_one_loop_held_and_one_running_is_still_judged_and_told(self) -> None:
        hold_off("ship", force_off_reason("ship"))
        admin = SimpleNamespace(key="an-admin", on=lambda _platform: "an-admin")
        with (
            patch.object(on_behalf_probe, "_admins", return_value=[admin]),
            patch.object(on_behalf_probe, "_refusal", return_value="an-admin: the approve identity is refused"),
        ):
            verify()
            assert states()["on-behalf"] is State.RED

        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

    def test_a_workflow_the_preset_runs_that_breaks_is_still_told(self) -> None:
        set_mode_override("off", reason="widened one loop at a time")
        Loop.objects.filter(name="followup").update(enabled=True)
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {COORDINATOR_WATCH_ENABLED: False}})

        verify()

        assert states()["coordinator-watch"] is State.RED
        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

    def test_one_release_is_told_once_however_often_init_runs(self) -> None:
        break_intake()

        verify()
        verify()

        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]
        assert len(self.posts()) == 1

    def test_the_next_release_that_is_still_broken_is_told_again(self) -> None:
        break_intake()

        verify()
        verify(release=NEXT_RELEASE)

        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}", f"{CARD_PREFIX}{NEXT_RELEASE}"]
        assert len(self.posts()) == 2

    def test_a_run_by_hand_names_no_release_and_tells_nobody(self) -> None:
        break_intake()

        err = verify(release="")

        assert "WARN step=critical-workflows critical:intake" in err
        assert card_markers() == []
        assert self.posts() == []

    def test_a_loop_a_person_switched_off_only_warns(self) -> None:
        hold_off("review", "paused while I look at the queue")
        LoopState.objects.create(name="inbox", status=LoopStatus.PAUSED)

        verify()

        assert states()["review-requests"] is State.WARN
        assert states()["owner-cards"] is State.WARN
        assert card_markers() == []

    def test_a_critical_loop_missing_from_the_table_is_told(self) -> None:
        break_intake()

        err = verify()

        assert "WARN step=critical-workflows critical:intake" in err
        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

    def test_slack_connected_with_no_admin_card_channel_is_red_and_a_channel_is_ok(self) -> None:
        with patch.object(critical_workflows, "configured_messaging_from_overlay", return_value=object()):
            verify()
            assert states()["owner-cards"] is State.RED
            assert len(self.posts()) == 1

            with patch.object(critical_workflows, "admin_card_channel", return_value="C0ADMINCARDS"):
                verify(release=NEXT_RELEASE)

                assert states()["owner-cards"] is State.OK
            assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

    def test_an_instance_without_a_chat_has_its_cards_on_the_dashboard(self) -> None:
        with patch.object(critical_workflows.OwnerMessagingTransport, "chat_is_set_up", return_value=False):
            verdict = critical_workflows.owner_cards_verdict()

        assert verdict == (State.OK, "no chat is set up, so each card waits on the dashboard")

    @pytest.mark.real_secret_store
    def test_an_api_key_with_no_subscription_login_is_a_setup_that_works(self) -> None:
        mount = Path(self.enterContext(tempfile.TemporaryDirectory()))
        on_file = mount_logins(mount, "factory-model-api-key")

        verify(on_file)

        with patch.dict("os.environ", on_file):
            assert states()["model-failover"] is State.OK
        assert card_markers() == []

    @pytest.mark.real_secret_store
    def test_failover_with_one_empty_lane_is_told_and_both_lanes_pass(self) -> None:
        ConfigSetting.objects.create(scope="", key="agent_harness_provider", value="subscription_then_api_key")
        self._enroll_personal_model_accounts()
        mount = Path(self.enterContext(tempfile.TemporaryDirectory()))
        on_file = mount_logins(mount, "factory-model-login", "factory-user-anthropic-ada--one")

        err = verify(on_file)

        assert "API key lane holds no credential" in err
        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

        mount_logins(mount, "factory-model-api-key")
        verify(on_file, release=NEXT_RELEASE)

        assert card_markers() == [f"{CARD_PREFIX}{RELEASE}"]

    @pytest.mark.real_secret_store
    def test_only_personal_credentials_do_not_make_instance_failover_ready(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_then_api_key")
        self._enroll_personal_model_accounts()
        mount = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = mount_logins(mount, "factory-user-claude-ada--one", "factory-user-anthropic-ada--one")

        with patch.dict("os.environ", env):
            state, reason = critical_workflows.model_failover_verdict()

        assert state is State.WARN
        assert "no model credential" in reason

    @staticmethod
    def _enroll_personal_model_accounts() -> None:
        operator = Operator.objects.create(gitlab_handle="ada")
        for kind in ("claude", "anthropic"):
            UserSecret.objects.create(
                operator=operator, kind=kind, label="one", container_id=f"factory-user-{kind}-ada--one"
            )

    def test_the_coordinator_watch_switched_off_is_red_and_switched_on_is_not(self) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {COORDINATOR_WATCH_ENABLED: False}})
        assert states()["coordinator-watch"] is State.RED

        ConfigSetting.objects.set_value("overlays", {OVERLAY: {COORDINATOR_WATCH_ENABLED: True}})
        assert states()["coordinator-watch"] is not State.RED

    def test_no_failover_configured_is_a_warning(self) -> None:
        ConfigSetting.objects.create(scope="", key="agent_harness_provider", value="subscription_oauth")
        mount = Path(self.enterContext(tempfile.TemporaryDirectory()))

        with patch.dict("os.environ", mount_logins(mount, "factory-user-claude-ada--one")):
            assert states()["model-failover"] is State.WARN

    def test_an_admin_the_on_behalf_chain_refuses_turns_the_on_behalf_workflow_red(self) -> None:
        admin = SimpleNamespace(key="an-admin", on=lambda _platform: "an-admin")
        with (
            patch.object(on_behalf_probe, "_admins", return_value=[admin]),
            patch.object(on_behalf_probe, "_refusal", return_value="an-admin: the approve identity is refused"),
        ):
            rows = {row.check: row for row in critical_workflow_rows()}

        on_behalf = rows[f"{critical_workflows.CHECK_PREFIX}on-behalf"]
        assert on_behalf.state is State.RED
        assert "the approve identity is refused" in on_behalf.detail

    def test_a_check_that_crashes_is_red_rather_than_skipped(self) -> None:
        with patch.object(critical_workflows, "configured_messaging_from_overlay", side_effect=RuntimeError("boom")):
            err = verify()

        assert "WARN step=critical-workflows critical:owner-cards" in err
        assert "RuntimeError" in err

    def test_a_card_that_cannot_be_recorded_still_sends_the_alert_and_init_goes_on(self) -> None:
        break_intake()

        with patch.object(critical_workflows, "ask", side_effect=RuntimeError("boom")):
            err = verify()

        assert "step=critical-workflows crashed" in err
        assert len(self.posts()) == 1


@pytest.mark.parametrize("workflow", CRITICAL_WORKFLOWS, ids=lambda workflow: workflow.id)
def test_every_loop_a_workflow_needs_is_a_registered_mini_loop(workflow: critical_workflows.CriticalWorkflow) -> None:
    assert set(workflow.loops) <= {loop.name for loop in iter_loops()}


def test_the_held_workflow_is_classed_as_a_card_the_server_settles() -> None:
    [kind] = [
        kind for kind in OWNER_CARD_KINDS if kind.settled_by == "box_probe/critical_workflows.py:CriticalWorkflow.row"
    ]
    assert (kind.name, kind.card_class) == (
        "a release's critical workflow whose every loop is held on purpose",
        CardClass.SERVER_SETTLES,
    )

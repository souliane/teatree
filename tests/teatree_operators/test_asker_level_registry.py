"""With the registry, an admin row ranks ADMIN; an approved operator who is not an admin ranks COLLEAGUE."""

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

import teatree
from teatree.core.admission_governor import YieldSignal
from teatree.core.factory.dropped_admin_line import record_dropped_admin_line
from teatree.core.factory.yield_gate import yield_collapse_denial
from teatree.core.models import ConfigSetting, DeferredQuestion, OperatorIdentity, Session, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.operator_identity import GoogleSignIn
from teatree.deployment_mode import MODE_SETTING, DeploymentMode
from teatree.loop.owner_identity import asker_level
from teatree.loop.question_binding import is_question_addressee
from teatree.loop.slack_answer.consumer import Consumer, consumer_of
from teatree.mcp.access import Caller, role_of
from teatree.mcp.iap import IAP_SOURCE
from teatree.mcp.sign_in import caller_for
from teatree.operators.first_admin import bootstrap_admin
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator
from teatree.types import AskerLevel
from teatree.utils.url_slug import slack_conversation_anchor

BOSS, CARL, AMY = "U0BOSS", "U0CARL", "U0AMY"
CARD_DM = "D0CARD"


def _backend() -> SimpleNamespace:
    return SimpleNamespace(user_id=BOSS, open_dm=lambda _user: CARD_DM)


class AskerLevelRegistryTestCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.owner_asks.question_answers.resolve_user_id", return_value=BOSS))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id=BOSS, holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="carl", role="admin", slack_id=CARL)
        Operator.objects.create(gitlab_handle="amy", slack_id=AMY)
        for handle in ("boss", "carl", "amy"):
            invite(handle)

    @staticmethod
    def _card() -> DeferredQuestion:
        return DeferredQuestion.objects.create(
            question="Can I ship?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps([{"label": "Yes", "description": "Go ahead."}]),
            slack_channel=CARD_DM,
            slack_ts="1800000000.000100",
        )

    @staticmethod
    def _consumer_of_stop(user: str) -> Consumer:
        unit = SimpleNamespace(text="stop", channel="D1")
        return consumer_of(unit, asker_level(user, _backend()), None, about_a_card=False, mentions_bot=False)


class TestTheLevel(AskerLevelRegistryTestCase):
    def test_an_admin_row_ranks_admin_and_an_approved_operator_ranks_colleague(self) -> None:
        assert [asker_level(user, _backend()) for user in (BOSS, CARL, AMY)] == [
            AskerLevel.ADMIN,
            AskerLevel.ADMIN,
            AskerLevel.COLLEAGUE,
        ]

    def test_a_demoted_admin_ranks_colleague_from_then_on(self) -> None:
        Operator.objects.set_role("carl", "collaborator", by="boss", where="test")

        assert asker_level(CARL, _backend()) is AskerLevel.COLLEAGUE


class TestADroppedLineIsAnAdminsByTheLevelAlone(AskerLevelRegistryTestCase):
    @staticmethod
    def signalled(user: str) -> bool:
        KnownIssue.objects.all().delete()
        with patch("teatree.core.factory.dropped_admin_line.messaging_from_overlay", return_value=_backend()):
            record_dropped_admin_line("example", {"user": user, "channel": "C1", "ts": "1.0"}, "self-output guard")
        return KnownIssue.objects.exists()

    def test_a_registry_admin_who_is_only_staff_leaves_a_signal_and_an_approved_operator_none(self) -> None:
        assert [self.signalled(user) for user in (BOSS, CARL, AMY)] == [True, True, False]

    def test_a_registry_admin_whose_user_is_staff_and_not_a_superuser_leaves_a_signal(self) -> None:
        carl = get_user_model().objects.get(operator__gitlab_handle="carl")
        get_user_model().objects.filter(pk=carl.pk).update(is_superuser=False)
        carl.refresh_from_db()

        assert (carl.is_staff, carl.is_superuser, self.signalled(CARL)) == (True, False, True)

    def test_a_superuser_leaves_a_signal_exactly_when_the_level_ranks_them_admin(self) -> None:
        root = get_user_model().objects.create(username="root", is_superuser=True, is_active=True)
        OperatorIdentity.objects.create(user=root, platform="slack", handle="U0ROOT")

        assert self.signalled("U0ROOT") is (asker_level("U0ROOT", _backend()) is AskerLevel.ADMIN)


class TestAYieldGateLaneIsAnAdminsByTheLevelAlone(AskerLevelRegistryTestCase):
    @staticmethod
    def lane_runs(slack_id: str) -> bool:
        anchor = slack_conversation_anchor(channel="D1", slack_ts=f"1.{Ticket.objects.count()}")
        ticket = Ticket.objects.create(overlay="example", issue_url=anchor, requested_by=f"slack:{slack_id}")
        session = Session.objects.create(ticket=ticket, overlay="example")
        lane = Task.objects.create(ticket=ticket, session=session, status=Task.Status.PENDING, phase="answering")
        with (
            patch(
                "teatree.core.factory.yield_gate.read_yield_signal", return_value=YieldSignal(completed=2, failed=21)
            ),
            patch("teatree.core.factory.yield_gate.messaging_from_overlay", return_value=_backend()),
        ):
            return yield_collapse_denial(lane) is None

    def test_a_registry_admins_lane_runs_while_the_yield_is_collapsed_and_an_approved_operators_does_not(self) -> None:
        assert [self.lane_runs(user) for user in (BOSS, CARL)] == [True, True]
        assert not self.lane_runs(AMY)

    def test_a_registry_admin_who_is_staff_and_not_a_superuser_has_a_lane_that_runs(self) -> None:
        get_user_model().objects.filter(operator__gitlab_handle="carl").update(is_superuser=False)

        assert self.lane_runs(CARL)


class TestWhatTheLevelAllows(AskerLevelRegistryTestCase):
    def test_an_operator_who_is_not_an_admin_does_not_stop_work_and_an_admin_does(self) -> None:
        assert self._consumer_of_stop(AMY) is not Consumer.BRAKE
        assert self._consumer_of_stop(CARL) is Consumer.BRAKE

    def test_an_operator_who_is_not_an_admin_does_not_answer_an_admin_card_and_an_admin_does(self) -> None:
        card = self._card()

        assert is_question_addressee(card, AMY, _backend()) is False
        assert is_question_addressee(card, CARL, _backend()) is True


class TestOneRegistryAnswersSlackAndMcp(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=False)

    def test_each_person_has_the_same_level_on_slack_and_on_mcp(self) -> None:
        self.enterContext(patch("teatree.owner_asks.question_answers.resolve_user_id", return_value=BOSS))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="boss", role="admin", slack_id=BOSS, holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="Carl", role="admin", slack_id=CARL)
        Operator.objects.create(gitlab_handle="amy", slack_id=AMY)
        Operator.objects.create(gitlab_handle="gone", slack_id="U0GONE", active=False)
        people = {"boss": BOSS, "carl": CARL, "amy": AMY, "gone": "U0GONE", "nobody": "U0NOBODY"}

        on_slack = {handle: asker_level(slack_id, _backend()) for handle, slack_id in people.items()}
        on_mcp = {handle: role_of(f"gitlab:{handle}") for handle in people}

        assert (
            on_slack
            == on_mcp
            == {
                "boss": AskerLevel.ADMIN,
                "carl": AskerLevel.ADMIN,
                "amy": AskerLevel.COLLEAGUE,
                "gone": AskerLevel.UNKNOWN,
                "nobody": AskerLevel.UNKNOWN,
            }
        )


class TestTheRegistryAloneMakesAnAdminOverMcp(TestCase):
    def _roles_of_the_first_admin_and_an_invited_person(self, mode: DeploymentMode) -> list[AskerLevel]:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: mode}))
        Operator.objects.all().delete()
        bootstrap_admin("boss", slack_id=BOSS)
        Operator.objects.create(gitlab_handle="amy", slack_id=AMY)
        callers = []
        for handle in ("boss", "amy"):
            invite(handle, google_email=f"{handle}@example.com")
            signed_in = GoogleSignIn(email=f"{handle}@example.com", hosted_domain="example.com")
            callers.append(caller_for(signed_in, IAP_SOURCE))
        return [caller.role for caller in callers if caller is not None]

    def test_on_a_company_instance_the_first_admin_is_one_and_an_invited_person_is_a_colleague(self) -> None:
        roles = self._roles_of_the_first_admin_and_an_invited_person(DeploymentMode.COMPANY)

        assert roles == [AskerLevel.ADMIN, AskerLevel.COLLEAGUE]

    def test_on_a_personal_instance_its_person_is_an_admin_and_an_invited_person_is_a_colleague(self) -> None:
        roles = self._roles_of_the_first_admin_and_an_invited_person(DeploymentMode.PERSONAL)

        assert roles == [AskerLevel.ADMIN, AskerLevel.COLLEAGUE]


class TestEverySignedInPersonIsAnAdminOnlyWhileTheRegistryServesThem(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.set_value("mcp_every_caller_is_admin", value=True)
        self.enterContext(patch("teatree.owner_asks.question_answers.resolve_user_id", return_value=BOSS))
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="amy", slack_id=AMY)
        invite("amy", google_email="amy@example.com")

    @staticmethod
    def _signed_in() -> Caller | None:
        return caller_for(GoogleSignIn(email="amy@example.com", hosted_domain="example.com"), IAP_SOURCE)

    def test_an_active_person_is_served_as_an_admin(self) -> None:
        caller = self._signed_in()

        assert caller is not None
        assert (caller.key, caller.role) == ("gitlab:amy", AskerLevel.ADMIN)

    def test_a_person_marked_inactive_is_refused(self) -> None:
        Operator.objects.filter(gitlab_handle="amy").update(active=False)

        assert self._signed_in() is None


_TEATREE = Path(teatree.__file__).parent


def _derives_a_level(tree: ast.Module) -> bool:
    compared = {
        id(node) for compare in ast.walk(tree) if isinstance(compare, ast.Compare) for node in ast.walk(compare)
    }
    return any(
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and (node.value.id, node.attr) in {("AskerLevel", "COLLEAGUE"), ("OperatorRole", "ADMIN")}
        and id(node) not in compared
        for node in ast.walk(tree)
    )


def test_only_the_registry_the_hookless_fallback_the_colleague_run_caller_and_the_dashboard_name_a_level() -> None:
    deriving = sorted(
        str(path.relative_to(_TEATREE))
        for path in _TEATREE.rglob("*.py")
        if _derives_a_level(ast.parse(path.read_text(encoding="utf-8")))
    )

    assert deriving == [
        "core/owner_dm/dashboard_channel.py",
        "loop/owner_identity.py",
        "mcp/access.py",
        "ops/models/operator.py",
    ]


def test_the_scan_sees_a_level_derived_anywhere_but_in_a_comparison() -> None:
    assert _derives_a_level(ast.parse("def f(row):\n    return AskerLevel.COLLEAGUE\n"))
    assert _derives_a_level(ast.parse("ADMINS = Operator.objects.filter(role=OperatorRole.ADMIN)\n"))
    assert not _derives_a_level(ast.parse("ok = level is AskerLevel.COLLEAGUE\n"))

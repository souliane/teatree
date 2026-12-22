"""Several people hold the admin role: each is accepted by their own Slack id, a plain operator is not."""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.forge_identity.users import ConfiguredOperators
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import OwnerAskError
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.ops.models.owner_proof import NotOwnerProofError, OwnerProof, ProofKind
from teatree.owner_asks.question_answers import accepted_owner_ids, is_owner
from teatree.owner_asks.recording import file_new_ask
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.ticket_intake.factory_instance import FactoryInstance
from teatree.user_secrets.personal_mailbox import open_for_admin
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV

FIRST, SECOND, PLAIN = "U0FIRST", "U0SECOND", "U0PLAIN"
_COMMAND = "teatree.ops.management.commands.operator_role"


def _set_role(handle: str, role: str, *extra: str, by: str = "first", terminal: bool = True) -> str:
    out = StringIO()
    with (
        patch(f"{_COMMAND}.direct_owner_action", return_value=terminal),
        patch(f"{_COMMAND}.gethostname", return_value="box-1"),
    ):
        call_command("operator_role", handle, role, "--by", by, *extra, stdout=out)
    return out.getvalue()


def _dm(user: str, ts: str) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=f"D{user}",
        slack_ts=ts,
        text="please keep the patch small",
        overlay=FACTORY_OVERLAY,
        context=DmContext(user_id=user),
    )
    assert row is not None
    return row


class SeveralAdminsTestCase(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="first", role="admin", slack_id=FIRST, holds_merge_pool=True)
        Operator.objects.create(gitlab_handle="Second", role="admin", slack_id=SECOND)
        Operator.objects.create(gitlab_handle="plain", slack_id=PLAIN)
        self.enterContext(patch("teatree.owner_asks.question_answers.resolve_user_id", return_value=FIRST))
        self.enterContext(patch("teatree.ops.models.owner_proof.resolve_user_id", return_value=FIRST))


class TestTheRegistryHoldsSeveralAdmins(SeveralAdminsTestCase):
    def test_two_active_admins_exist_and_are_listed_by_handle_ahead_of_the_operators(self) -> None:
        Operator.objects.create(gitlab_handle="gone", role="admin", slack_id="U0GONE", active=False)

        assert Operator.objects.admin_handles() == ("first", "Second")
        assert Operator.objects.admin_slack_ids() == frozenset({FIRST, SECOND})
        assert Operator.objects.active_handles() == ("first", "Second", "plain")
        assert FactoryInstance.of(DefaultOverlay().config).admins == ("first", "Second")


class TestAnyAdminApproves(SeveralAdminsTestCase):
    def test_a_tap_or_reply_binds_for_each_admin_and_not_for_a_plain_operator(self) -> None:
        assert is_owner(FIRST, FIRST)
        assert is_owner(SECOND, FIRST)
        assert not is_owner(PLAIN, FIRST)
        assert accepted_owner_ids(FIRST) == {FIRST, SECOND}

    def test_nobody_is_accepted_while_no_configured_id_resolves(self) -> None:
        assert not is_owner(SECOND, "")

    def test_a_proof_from_either_admin_holds_and_a_plain_operators_is_refused(self) -> None:
        for slack_id in (FIRST, SECOND):
            OwnerProof(
                kind=ProofKind.OWNER_MESSAGE, ref=f"D1:{slack_id}", slack_id=slack_id, at=timezone.now()
            ).require()

        with pytest.raises(NotOwnerProofError):
            OwnerProof(kind=ProofKind.OWNER_MESSAGE, ref="D1:9.0", slack_id=PLAIN, at=timezone.now()).require()

    def test_a_demoted_admin_is_refused_from_then_on(self) -> None:
        _set_role("Second", "collaborator")

        assert not is_owner(SECOND, FIRST)
        with pytest.raises(NotOwnerProofError):
            OwnerProof(kind=ProofKind.OWNER_MESSAGE, ref="D1:9.1", slack_id=SECOND, at=timezone.now()).require()

    def test_each_admins_direct_message_is_kept_under_their_own_row_and_an_operators_is_not_kept(self) -> None:
        kept = OwnerAskMessage.objects.capture_pending_chat(_dm(SECOND, "1.000100"))

        assert kept is not None
        assert kept.asker.gitlab_handle == "Second"
        assert OwnerAskMessage.objects.capture_pending_chat(_dm(PLAIN, "1.000200")) is None


class TestOnePersonSurfaces(SeveralAdminsTestCase):
    def test_a_card_for_an_unregistered_assignee_goes_to_the_configured_destination_never_to_an_admin_row(self) -> None:
        assert Operator.objects.card_recipient("stranger", owner_id="C0ADMINS") == "C0ADMINS"
        assert Operator.objects.card_recipient("plain", owner_id="C0ADMINS") == PLAIN

    def test_a_merge_in_an_admins_name_stays_with_the_one_who_holds_the_pool(self) -> None:
        _set_role("plain", "admin")

        assert ConfiguredOperators.resolve() == "first"

    def test_no_merge_account_resolves_while_no_admin_holds_a_pool(self) -> None:
        Operator.objects.update(holds_merge_pool=False)

        assert ConfiguredOperators.resolve() == ""

    def test_an_ask_typed_on_the_command_line_is_the_named_admins_else_the_pool_holders(self) -> None:
        unnamed = file_new_ask("keep the patch small", summary="small patch")
        named = file_new_ask("keep the patch smaller", summary="smaller patch", asker="second")

        assert (unnamed.asker.gitlab_handle, named.asker.gitlab_handle) == ("first", "Second")

    def test_an_unnamed_ask_is_refused_while_several_are_active_and_none_holds_the_pool(self) -> None:
        Operator.objects.update(holds_merge_pool=False)

        with pytest.raises(OwnerAskError, match="must be named"):
            file_new_ask("keep the patch small", summary="small patch")

    def test_the_outbox_sync_must_name_its_requester_and_the_other_commands_act_for_the_pool_holder(self) -> None:
        out = StringIO()
        with patch("teatree.ops.management.commands.asks.snapshot.publish_current", return_value={}):
            call_command("asks", "import", stdout=out)

        assert out.getvalue().startswith("created []")
        with patch("teatree.user_secrets.personal_mailbox.open_for") as opened:
            open_for_admin()
        opened.assert_called_once_with("gitlab:first")

    def test_an_ask_named_for_a_plain_operator_is_refused(self) -> None:
        with pytest.raises(OwnerAskError, match="not an active admin"):
            file_new_ask("keep the patch small", summary="small patch", asker="plain")


class TestARoleChangeNeedsAnAdminActorAndIsRecorded(SeveralAdminsTestCase):
    def test_it_makes_a_third_person_an_admin_and_back_and_leaves_the_others_alone(self) -> None:
        assert "plain is now admin" in _set_role("PLAIN", "admin")
        assert Operator.objects.admin_handles() == ("first", "plain", "Second")

        assert "plain is now collaborator" in _set_role("plain", "collaborator")
        assert Operator.objects.admin_handles() == ("first", "Second")

    def test_it_is_safe_to_repeat(self) -> None:
        assert "already admin" in _set_role("second", "admin")

    def test_an_unknown_handle_an_inactive_row_and_an_unknown_role_are_refused(self) -> None:
        Operator.objects.create(gitlab_handle="gone", slack_id="U0GONE", active=False)

        for handle, role in (("nobody", "admin"), ("gone", "admin"), ("plain", "owner")):
            with self.subTest(handle=handle, role=role), pytest.raises(CommandError):
                _set_role(handle, role)

    def test_the_merge_pool_moves_to_the_admin_named_with_merge_pool(self) -> None:
        assert "plain holds the merge pool" in _set_role("plain", "admin", "--merge-pool")
        assert Operator.objects.merge_account_handle() == "plain"
        assert list(Operator.objects.filter(holds_merge_pool=True).values_list("gitlab_handle", flat=True)) == ["plain"]

    def test_the_merge_pool_is_held_only_by_an_admin(self) -> None:
        with pytest.raises(CommandError, match="only an admin holds the merge pool"):
            _set_role("plain", "collaborator", "--merge-pool")

        assert Operator.objects.merge_account_handle() == "first"

    def test_a_role_change_whose_merge_pool_hand_over_is_refused_changes_nothing(self) -> None:
        with pytest.raises(CommandError, match="only an admin holds the merge pool"):
            _set_role("second", "collaborator", "--merge-pool")

        assert Operator.objects.admin_handles() == ("first", "Second")

    def test_the_admin_who_holds_the_merge_pool_is_not_demoted(self) -> None:
        with pytest.raises(CommandError, match="merge pool"):
            _set_role("first", "collaborator")

    def test_it_is_refused_outside_an_admins_own_terminal_and_changes_nothing(self) -> None:
        with pytest.raises(CommandError, match="own terminal"):
            _set_role("plain", "admin", terminal=False)

        assert Operator.objects.admin_handles() == ("first", "Second")

    def test_the_real_detector_refuses_a_dispatched_agent(self) -> None:
        with patch.dict("os.environ", {DISPATCHED_AGENT_ENV: "1"}), pytest.raises(CommandError, match="own terminal"):
            call_command("operator_role", "plain", "admin", "--by", "first", stdout=StringIO())

    def test_the_actor_must_be_an_active_admin(self) -> None:
        for actor in ("plain", "nobody", ""):
            with self.subTest(actor=actor), pytest.raises(CommandError, match="not an active admin"):
                _set_role("plain", "admin", by=actor)

    def test_the_row_shows_who_changed_the_role_when_and_from_where(self) -> None:
        before = timezone.now()

        _set_role("plain", "admin", by="SECOND")

        row = Operator.objects.get(gitlab_handle="plain")
        assert (row.role_changed_by, row.role_changed_from) == ("Second", "terminal on box-1")
        assert row.role_changed_at >= before

    def test_the_tool_bridge_offers_no_role_change(self) -> None:
        with pytest.raises(CommandError):
            call_command("operators", "set-role", "plain", "admin", stdout=StringIO())
        assert "set-role" not in json.dumps(DefaultOverlay().get_tool_commands())


class TestTheRegistryPage(SeveralAdminsTestCase):
    def _sign_in_as(self, handle: str) -> None:
        user = get_user_model().objects.create_superuser(handle.lower(), f"{handle}@example.test", "pw")
        Operator.objects.filter(gitlab_handle=handle).update(user=user)
        self.client.force_login(user)

    def _post_role(self, handle: str, role: str) -> None:
        row = Operator.objects.get(gitlab_handle=handle)
        self.client.post(
            reverse("admin:ops_operator_change", args=[row.pk]),
            {"gitlab_handle": row.gitlab_handle, "slack_id": row.slack_id, "role": role, "team": "", "active": "on"},
        )

    def test_a_signed_in_plain_operator_changes_no_role(self) -> None:
        self._sign_in_as("plain")

        self._post_role("plain", "admin")

        assert Operator.objects.admin_handles() == ("first", "Second")

    def test_a_signed_in_admin_changes_a_role_and_the_row_shows_it(self) -> None:
        self._sign_in_as("Second")

        self._post_role("plain", "admin")

        row = Operator.objects.get(gitlab_handle="plain")
        assert (row.role, row.role_changed_by, row.role_changed_from) == ("admin", "Second", "registry page")

    def _post_row(self, handle: str, **changes: str) -> int:
        row = Operator.objects.get(gitlab_handle=handle)
        fields = {"gitlab_handle": row.gitlab_handle, "slack_id": row.slack_id, "role": row.role, "team": ""}
        fields |= {"active": "on"} | changes
        response = self.client.post(reverse("admin:ops_operator_change", args=[row.pk]), fields)
        return response.status_code

    def test_a_signed_in_plain_operator_changes_nothing_on_an_admins_row(self) -> None:
        self._sign_in_as("plain")
        before = list(Operator.objects.values_list("gitlab_handle", "slack_id", "active", "user_id").order_by("pk"))

        self._post_row("first", slack_id=PLAIN)
        self._post_row("Second", gitlab_handle="plain-too")
        self._post_row("first", active="")

        after = list(Operator.objects.values_list("gitlab_handle", "slack_id", "active", "user_id").order_by("pk"))
        assert after == before
        assert PLAIN not in accepted_owner_ids(FIRST)

    def test_a_signed_in_plain_operator_changes_no_authority_on_their_own_row(self) -> None:
        self._sign_in_as("plain")
        own = Operator.objects.get(gitlab_handle="plain")

        self._post_row("plain", slack_id="U0OTHER", active="")

        assert Operator.objects.filter(pk=own.pk, slack_id=PLAIN, active=True, user_id=own.user_id).exists()

    def test_a_signed_in_plain_operator_adds_and_deletes_no_row(self) -> None:
        self._sign_in_as("plain")
        first = Operator.objects.get(gitlab_handle="first")

        self.client.post(
            reverse("admin:ops_operator_add"),
            {"gitlab_handle": "newcomer", "slack_id": "U0NEW", "role": "collaborator", "team": "", "active": "on"},
        )
        self.client.post(reverse("admin:ops_operator_delete", args=[first.pk]), {"post": "yes"})

        assert sorted(Operator.objects.values_list("gitlab_handle", flat=True)) == ["Second", "first", "plain"]

    def test_the_page_keeps_the_merge_pool_holder_an_admin(self) -> None:
        self._sign_in_as("Second")
        row = Operator.objects.get(gitlab_handle="first")

        response = self.client.post(
            reverse("admin:ops_operator_change", args=[row.pk]),
            {"gitlab_handle": "first", "slack_id": FIRST, "role": "collaborator", "team": "", "active": "on"},
        )

        assert Operator.objects.admin_handles() == ("first", "Second")
        assert "merge pool" in response.content.decode()

    def test_an_admins_role_change_on_the_page_goes_through_the_one_role_change(self) -> None:
        self._sign_in_as("Second")

        with patch.object(type(Operator.objects), "set_role", autospec=True, return_value="") as set_role:
            self._post_role("plain", "admin")

        set_role.assert_called_once()
        assert set_role.call_args.kwargs == {"by": "Second", "where": "registry page"}

    def test_a_new_row_on_the_page_starts_as_a_collaborator(self) -> None:
        self._sign_in_as("Second")

        self.client.post(
            reverse("admin:ops_operator_add"),
            {"gitlab_handle": "newcomer", "slack_id": "U0NEW", "role": "admin", "team": "", "active": "on"},
        )

        assert Operator.objects.get(gitlab_handle="newcomer").role == "collaborator"

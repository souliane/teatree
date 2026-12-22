from dataclasses import dataclass
from io import StringIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import transaction
from django.test import Client, TestCase

from teatree.core.models import ConfigSetting, OnBehalfApproval, OnBehalfAudit, OperatorIdentity, Ticket
from teatree.core.models.operator_identity import GoogleSignIn
from teatree.core.notify_targets import addressee_for
from teatree.core.operator_auth.registered_slack_people import registered_operator_slack_ids
from teatree.core.overlay_loader import get_overlay
from teatree.mcp.access import Caller
from teatree.mcp.iap import IAP_SOURCE
from teatree.mcp.sign_in import caller_for
from teatree.operators.operator_link import link_gaps
from teatree.ops.models import Operator
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import AskerLevel

_OAUTH = "teatree.core.operator_auth.operator_oauth"
_PASSWORD = "a-usable-password-for-tests"


def _invite(handle: str) -> str:
    out = StringIO()
    call_command("operators", "invite", handle, stdout=out)
    return out.getvalue()


def _identities(user: object) -> list[tuple[str, str]]:
    return sorted(OperatorIdentity.objects.filter(user=user).values_list("platform", "handle"))


def _state() -> dict[str, set[tuple[object, ...]]]:
    users = get_user_model().objects.values_list("pk", "username", "is_staff", "is_superuser", "is_active", "password")
    identities = OperatorIdentity.objects.values_list("pk", "user_id", "platform", "handle", "external_id")
    return {
        "users": set(users),
        "identities": set(identities),
        "rows": set(Operator.objects.values_list("pk", "user_id")),
    }


class _GitLab:
    def __init__(self, username: str = "Amy", forge_id: int = 42) -> None:
        self.profile = {"username": username, "id": forge_id}

    def request(self, method: str, url: str, **_: object) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "t"}, request=httpx.Request(method, url))

    def get(self, url: str, **_: object) -> httpx.Response:
        return httpx.Response(200, json=self.profile, request=httpx.Request("GET", url))


@dataclass(frozen=True, slots=True)
class Cell:
    users: tuple[str, ...] = ()
    identities: tuple[tuple[str, str, str, str], ...] = ()
    row_user: str = ""
    other_row_user: str = ""
    refused: str = ""
    said: str = ""
    linked_to: str = ""
    gitlab: str = ""


_CELLS = {
    "a: nothing exists yet": Cell(linked_to="amy", said="created the user", gitlab="amy"),
    "b: an unlinked user holds the handle": Cell(
        users=("u",),
        identities=(("u", "gitlab", "amy", ""),),
        linked_to="u",
        said="linked the registry row",
        gitlab="amy",
    ),
    "c: a user another row points at holds the handle": Cell(
        users=("u",),
        identities=(("u", "gitlab", "amy", ""),),
        other_row_user="u",
        refused="already linked to registry row Other",
    ),
    "d: the row's user holds the handle and has signed in": Cell(
        users=("a",),
        identities=(("a", "gitlab", "amy", "42"),),
        row_user="a",
        linked_to="a",
        said="made the user an approved operator",
        gitlab="amy",
    ),
    "e: the row's user signed in under a renamed GitLab account": Cell(
        users=("a",),
        identities=(("a", "gitlab", "amy-renamed", "42"),),
        row_user="a",
        linked_to="a",
        said="made the user an approved operator",
        gitlab="amy-renamed",
    ),
    "f: the row's user holds no GitLab identity": Cell(
        users=("a",), row_user="a", linked_to="a", said="created the GitLab identity", gitlab="amy"
    ),
    "g: another user holds the handle of a linked row": Cell(
        users=("a", "b"),
        identities=(("b", "gitlab", "amy", ""),),
        row_user="a",
        refused="already belongs to another user",
    ),
    "h: a user is named like the handle and holds no identity": Cell(
        users=("amy",), linked_to="amy", said="made the user an approved operator", gitlab="amy"
    ),
    "i: another user holds the Slack id": Cell(
        users=("b",), identities=(("b", "slack", "U0AMY", ""),), refused="U0AMY already belongs to another user"
    ),
    "j: the user named like the handle holds another GitLab account": Cell(
        users=("amy",),
        identities=(("amy", "gitlab", "someone-else", ""),),
        refused="already holds a GitLab identity under another handle",
    ),
}


class TestInviteStateTable(TestCase):
    def _seed(self, cell: Cell) -> Operator:
        Operator.objects.all().delete()
        users = {
            name: get_user_model().objects.create_user(name, f"{name}@example.test", _PASSWORD) for name in cell.users
        }
        for owner, platform, handle, external_id in cell.identities:
            OperatorIdentity.objects.create(
                user=users[owner], platform=platform, handle=handle, external_id=external_id
            )
        if cell.other_row_user:
            Operator.objects.create(gitlab_handle="Other", slack_id="U0OTHER", user=users[cell.other_row_user])
        return Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY", user=users.get(cell.row_user))

    def _assert_refused(self, cell: Cell) -> None:
        before = _state()

        with self.assertRaisesMessage(CommandError, cell.refused):
            _invite("amy")

        assert _state() == before

    def _assert_invited(self, cell: Cell, row: Operator) -> None:
        before = _state()

        output = _invite("amy")

        person = Operator.objects.get(pk=row.pk).user
        assert person is not None
        assert person.get_username() == cell.linked_to
        assert (person.is_staff, person.is_superuser, person.is_active, person.has_usable_password()) == (
            False,
            True,
            True,
            False,
        )
        assert _identities(person) == [("gitlab", cell.gitlab), ("slack", "U0AMY")]
        assert before["identities"] <= _state()["identities"]
        assert {user for user in before["users"] if user[1] != cell.linked_to} <= _state()["users"]
        assert cell.said in output

        settled = _state()
        assert "already linked" in _invite("amy")
        assert _state() == settled

    def test_every_cell_of_the_state_table_is_pinned(self) -> None:
        for name, cell in _CELLS.items():
            with self.subTest(cell=name), transaction.atomic():
                row = self._seed(cell)
                if cell.refused:
                    self._assert_refused(cell)
                else:
                    self._assert_invited(cell, row)
                transaction.set_rollback(True)


class TestInviteRefusesARowThatCannotBeInvited(TestCase):
    def test_nothing_is_written(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="gone", slack_id="U0GONE", active=False)
        Operator.objects.create(gitlab_handle="mute")
        before = _state()

        with patch.object(get_overlay(FACTORY_OVERLAY).config, "messaging_backend", "slack"):
            for handle, reason in (
                ("nobody", "no registry row for nobody"),
                ("gone", "inactive"),
                ("mute", "Slack id"),
            ):
                with self.subTest(handle=handle), self.assertRaisesMessage(CommandError, reason):
                    _invite(handle)

        assert _state() == before


class TestAnInvitedColleagueSignsInWithGitLab(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY")
        ConfigSetting.objects.create(
            scope="",
            key="operator_oauth_apps",
            value={
                "gitlab": {
                    "client_id": "client",
                    "client_secret_pass_key": "gitlab/oauth-app",
                    "redirect_uri": "http://127.0.0.1:18000/login/oauth/gitlab/callback/",
                }
            },
        )

    def _sign_in(self, forge: _GitLab | None = None, client: Client | None = None) -> int:
        client = client or self.client
        with (
            patch(f"{_OAUTH}.client_for_url", return_value=forge or _GitLab()),
            patch(f"{_OAUTH}.read_pass", return_value="s"),
        ):
            start = client.get("/login/oauth/gitlab/start/")
            state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
            return client.get("/login/oauth/gitlab/callback/", {"code": "c", "state": state}).status_code

    def test_the_invited_operator_signs_in_as_the_user_the_command_made_and_reaches_no_admin_page(self) -> None:
        _invite("amy")

        assert self._sign_in() == 302
        assert self.client.session["_auth_user_id"] == str(get_user_model().objects.get(username="amy").pk)
        assert self.client.get("/admin/").status_code == 302

    def test_an_invited_admin_reaches_the_admin(self) -> None:
        Operator.objects.filter(gitlab_handle="Amy").update(role="admin")
        _invite("amy")

        assert self._sign_in() == 302
        assert self.client.get("/admin/").status_code == 200

    def _invite_then_rename_on_gitlab(self) -> None:
        _invite("amy")
        assert self._sign_in() == 302
        assert self._sign_in(_GitLab("amy-renamed"), client=Client()) == 302

    def test_a_renamed_gitlab_account_is_still_a_linked_row_for_the_probe(self) -> None:
        self._invite_then_rename_on_gitlab()

        assert link_gaps().rows == ()

    def test_a_stranger_on_the_old_handle_is_refused_after_the_colleague_renamed_and_was_invited_again(self) -> None:
        self._invite_then_rename_on_gitlab()
        _invite("amy")

        stranger = Client()

        assert self._sign_in(_GitLab("Amy", forge_id=99), client=stranger) == 403
        assert "_auth_user_id" not in stranger.session


class TestAnInvitedPersonWhoseSlackIdChanged(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        row = Operator.objects.create(gitlab_handle="Amy", slack_id="U0OLD")
        _invite("amy")
        Operator.objects.filter(pk=row.pk).update(slack_id="U0NEW")

    def test_only_the_new_id_receives_ticket_messages_and_counts_as_a_registered_operator(self) -> None:
        output = _invite("amy")

        ticket = Ticket.objects.create(requested_by="gitlab:amy")
        assert addressee_for(ticket, owner_id="U0OWNER").user_id == "U0NEW"
        assert registered_operator_slack_ids() == {"U0NEW"}
        assert "replaced the Slack identity" in output
        assert link_gaps().rows == ()

    def test_records_that_name_the_old_id_follow_the_person_to_the_new_one(self) -> None:
        ticket = Ticket.objects.create(requested_by="slack:U0OLD")
        approval = OnBehalfApproval.record(target="group/repo!7", action="post_comment", approver_id="slack:U0OLD")
        audit = OnBehalfAudit.objects.create(
            approval=approval, target="group/repo!7", action="post_comment", approver_id="slack:U0OLD"
        )

        _invite("amy")

        ticket.refresh_from_db()
        approval.refresh_from_db()
        audit.refresh_from_db()
        assert ticket.requested_by == "slack:U0NEW"
        assert approval.approver_id == "slack:U0NEW"
        assert audit.approver_id == "slack:U0NEW"
        assert addressee_for(ticket, owner_id="U0OWNER").user_id == "U0NEW"


def _signed_in(email: str) -> Caller | None:
    return caller_for(GoogleSignIn(email, hosted_domain=email.rpartition("@")[2]), IAP_SOURCE)


class TestInviteRecordsTheGoogleSignIn(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle="Amy", slack_id="U0AMY", role="admin")
        ConfigSetting.objects.set_value("self_signup_email_domain", "example.com")

    def _invite_with(self, email: str) -> str:
        out = StringIO()
        call_command("operators", "invite", "amy", "--google-email", email, stdout=out)
        return out.getvalue()

    def test_the_invited_email_signs_in_to_the_mcp_server_as_that_admin(self) -> None:
        said = self._invite_with("Amy@Example.com")

        caller = _signed_in("amy@example.com")
        assert "created the Google identity" in said
        assert caller is not None
        assert (caller.key, caller.role, caller.source) == ("gitlab:amy", AskerLevel.ADMIN, "iap")

    def test_a_new_email_replaces_the_old_one(self) -> None:
        self._invite_with("amy@example.com")

        said = self._invite_with("amy.new@example.com")

        old, new = _signed_in("amy@example.com"), _signed_in("amy.new@example.com")
        assert "replaced the Google identity" in said
        assert old is None
        kept = OperatorIdentity.objects.get(platform="google", handle="amy@example.com").user
        assert kept.is_active is False
        assert not kept.operator_identities.exclude(platform="google").exists()
        assert new is not None
        assert (new.key, new.role) == ("gitlab:amy", AskerLevel.ADMIN)

    def test_an_invite_gives_a_replaced_address_back(self) -> None:
        self._invite_with("amy@example.com")
        self._invite_with("amy.new@example.com")

        self._invite_with("amy@example.com")

        back = _signed_in("amy@example.com")
        assert back is not None
        assert (back.key, back.role) == ("gitlab:amy", AskerLevel.ADMIN)
        assert _signed_in("amy.new@example.com") is None

    def test_a_person_who_signed_themselves_up_is_made_the_invited_one_with_no_second_user(self) -> None:
        signed_up = _signed_in("amy@example.com")
        assert signed_up is not None
        assert (signed_up.key, signed_up.role) == ("google:amy@example.com", AskerLevel.COLLEAGUE)

        said = self._invite_with("amy@example.com")

        invited = _signed_in("amy@example.com")
        assert "created the user" in said
        assert invited is not None
        assert (invited.key, invited.role) == ("gitlab:amy", AskerLevel.ADMIN)
        assert get_user_model().objects.filter(username__startswith="google-").count() == 0
        assert OperatorIdentity.objects.filter(platform="google", handle="amy@example.com").count() == 1

    def test_a_staff_user_who_holds_the_email_is_not_taken_over(self) -> None:
        staff = get_user_model().objects.create(username="root", is_staff=True)
        OperatorIdentity.objects.create(user=staff, platform="google", handle="amy@example.com")

        with self.assertRaisesMessage(CommandError, "already belongs to another user"):
            self._invite_with("amy@example.com")

        assert get_user_model().objects.filter(username="root").exists()

    def test_an_email_another_person_holds_is_refused(self) -> None:
        Operator.objects.create(gitlab_handle="Bo", slack_id="U0BO")
        self._invite_with("shared@example.com")
        out = StringIO()

        with self.assertRaisesMessage(CommandError, "already belongs to another user"):
            call_command("operators", "invite", "bo", "--google-email", "shared@example.com", stdout=out)

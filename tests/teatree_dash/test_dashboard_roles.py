"""The dashboard's collaborator and admin roles are enforced by the server on every request."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase
from django.urls import URLPattern

from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of, grant
from teatree.dash import urls as dash_urls
from teatree.dash.access_policy import POLICY, guarded
from teatree.ops.models import Operator
from tests.factories import TicketFactory

_ROLES = (None, DashRole.COLLABORATOR, DashRole.ADMIN)
_TICKET_KWARGS = {"ticket_id": 1}


def _person(username: str, role: DashRole | None) -> Client:
    user = get_user_model().objects.create(username=username)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=username)
    if role is not None:
        # A person with a GitLab identity stays signed in only while the operator registry holds them.
        slack_id = f"U0{username.upper()}"
        Operator.objects.create(gitlab_handle=username, slack_id=slack_id, role=role.name.lower(), user=user)
    grant(user.pk, role)
    client = Client()
    client.force_login(user)
    return client


def _ran(request: object, **_: object) -> HttpResponse:
    return HttpResponse("ran")


class TestEveryDashboardAddressHasItsPolicy(TestCase):
    def test_the_table_names_exactly_the_addresses_the_dashboard_serves_and_each_is_guarded(self) -> None:
        patterns = [pattern for pattern in dash_urls.urlpatterns if isinstance(pattern, URLPattern)]

        assert {pattern.name for pattern in patterns} == set(POLICY)
        assert all(hasattr(pattern.callback, "__wrapped__") for pattern in patterns)


class TestWhatEachRoleMayDo(TestCase):
    def call(self, name: str, role: DashRole | None, method: str) -> int:
        user = get_user_model().objects.create(username=f"{name}-{role}-{method}", is_active=True)
        grant(user.pk, role)
        request = RequestFactory().generic(method, "/dash/")
        request.user = user if role is not None else AnonymousUser()
        return guarded(name, _ran)(request, **_TICKET_KWARGS).status_code

    def test_a_collaborator_writes_only_where_a_page_lets_them_and_an_admin_everywhere(self) -> None:
        for name, policy in POLICY.items():
            for role in _ROLES:
                for method in ("GET", "POST"):
                    with self.subTest(name=name, role=role, method=method):
                        needed = policy.write if method == "POST" else policy.read
                        may = role is not None and role >= needed
                        if may and policy.own_ticket and method == "POST" and role < DashRole.ADMIN:
                            may = False

                        assert (self.call(name, role, method) == 200) is may


class TestACollaboratorChangesOnlyTheirOwnTickets(TestCase):
    def test_a_ticket_they_asked_for_passes_the_guard_and_another_person_s_is_refused(self) -> None:
        collaborator = _person("bo", DashRole.COLLABORATOR)
        mine = TicketFactory(requested_by="gitlab:bo")
        theirs = TicketFactory(requested_by="gitlab:amy")

        own = collaborator.post(f"/dash/tickets/{mine.pk}/transition/", {"action": "no-such-action"})
        another = collaborator.post(f"/dash/tickets/{theirs.pk}/transition/", {"action": "no-such-action"})

        assert (own.status_code, another.status_code) == (400, 403)

    def test_a_collaborator_reads_another_persons_ticket_changes_nothing_on_it_and_never_reaches_the_settings(
        self,
    ) -> None:
        collaborator = _person("co", DashRole.COLLABORATOR)
        ticket = TicketFactory(requested_by="gitlab:amy")

        assert collaborator.get("/dash/board/").status_code == 200
        assert collaborator.get(f"/dash/tickets/{ticket.pk}/").status_code == 200
        assert collaborator.post(f"/dash/tickets/{ticket.pk}/transition/", {"action": "x"}).status_code == 403
        assert collaborator.get("/dash/settings/").status_code == 403

    def test_a_person_in_no_role_is_sent_to_sign_in_and_an_admin_reaches_the_settings(self) -> None:
        nobody = _person("no", None)
        admin = _person("ad", DashRole.ADMIN)

        assert nobody.get("/dash/board/").status_code == 302
        assert admin.get("/dash/settings/").status_code == 200


class TestRoleOf(TestCase):
    def test_a_staff_user_is_an_admin_a_deactivated_person_has_no_role_and_a_grant_replaces_the_last_one(self) -> None:
        superuser = get_user_model().objects.create(username="root", is_staff=True)
        person = get_user_model().objects.create(username="pa")
        grant(person.pk, DashRole.ADMIN)
        grant(person.pk, DashRole.COLLABORATOR)
        held = list(person.groups.values_list("name", flat=True))
        get_user_model().objects.filter(pk=person.pk).update(is_active=False)
        person.refresh_from_db()

        assert (dashboard_role_of(superuser), held, dashboard_role_of(person)) == (
            DashRole.ADMIN,
            ["collaborator"],
            None,
        )

    def test_a_member_of_the_admin_group_who_is_not_staff_holds_the_admin_role(self) -> None:
        person = get_user_model().objects.create(username="pb")
        grant(person.pk, DashRole.ADMIN)

        assert (person.is_staff, dashboard_role_of(person)) == (False, DashRole.ADMIN)

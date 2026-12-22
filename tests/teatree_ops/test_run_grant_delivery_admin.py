from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from teatree.core.models import Session, Task, Ticket
from teatree.ops.models import RunGrantDelivery


class TestRunGrantDeliveryAdmin(TestCase):
    def setUp(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("root", "root@example.test", "pw"))
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        self.row = RunGrantDelivery.objects.create(
            task=task, token_hash="a" * 64, outcome="ran_without_grant", reason="the bridge refused the run token"
        )

    def test_the_app_index_lists_the_page_the_incident_text_names(self) -> None:
        response = self.client.get(reverse("admin:app_list", args=["ops"]))

        assert response.status_code == 200
        assert "Run grant deliveries" in response.content.decode()

    def test_the_changelist_shows_each_rows_outcome_and_keeps_its_captured_reason_off_the_list(self) -> None:
        response = self.client.get(reverse("admin:ops_rungrantdelivery_changelist"))

        body = response.content.decode()
        assert response.status_code == 200
        assert "Ran Without Grant" in body
        assert "the bridge refused the run token" not in body

    def test_no_row_can_be_added_changed_or_deleted_from_the_admin(self) -> None:
        add = self.client.get(reverse("admin:ops_rungrantdelivery_add"))
        change = self.client.post(
            reverse("admin:ops_rungrantdelivery_change", args=[self.row.pk]),
            {"outcome": "delivered", "reason": "edited"},
        )
        delete = self.client.post(reverse("admin:ops_rungrantdelivery_delete", args=[self.row.pk]), {"post": "yes"})

        assert (add.status_code, change.status_code, delete.status_code) == (403, 403, 403)
        stored = RunGrantDelivery.objects.get()
        assert (stored.outcome, stored.reason) == ("ran_without_grant", "the bridge refused the run token")

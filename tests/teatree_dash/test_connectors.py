# test-path: cross-cutting — a dashboard page read through the HTTP client; its imports are the core rows it seeds.
import re
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.test import override_settings
from django.urls import reverse

from teatree.core.connector_keys import Connector
from teatree.core.connector_preflight import run_connector_preflight
from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS
from teatree.core.models import IncomingEvent, Worktree
from teatree.core.overlay import OverlayBase, ProvisionStep
from teatree.core.overlays.connectors import ConnectorProbe
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase


def _refuse() -> None:
    msg = "Slack auth.test failed: missing_scope"
    raise RuntimeError(msg)


class _Overlay(OverlayBase):
    def get_repos(self) -> list[str]:
        return ["backend"]

    def get_provision_steps(self, worktree: Worktree) -> list[ProvisionStep]:
        _ = worktree
        return []

    def connector_preflight(self) -> list[ConnectorProbe]:
        return [ConnectorProbe(Connector.MESSENGER, _refuse), ConnectorProbe(Connector.FORGE, lambda: None)]


def _row(body: str, attribute: str, key: str) -> str:
    match = re.search(rf'<(tr|li) data-{attribute}="{re.escape(key)}">(.*?)</\1>', body, re.DOTALL)
    assert match is not None, key
    return match[2]


@override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class TestTheHealthPageListsConnectorsAndEventSources(TestCase):
    def setUp(self) -> None:
        overlays = {"acme": _Overlay()}
        self.enterContext(patch("teatree.core.connector_preflight.get_all_overlays", return_value=overlays))
        self.enterContext(patch("teatree.dash.connectors.get_all_overlays", return_value=overlays))
        INGEST_COUNTERS.reset()
        self.addCleanup(INGEST_COUNTERS.reset)

    def deliver(self, kind: str, project_id: int, origin: str) -> None:
        payload = {"object_kind": kind, "project": {"id": project_id, "path_with_namespace": f"team/p{project_id}"}}
        ingest(
            gitlab_ingestion_record(payload, delivery_id=f"d-{kind}", event_header="", origin=origin, occurred_at=None)
        )

    def test_each_connector_shows_its_last_preflight_health(self) -> None:
        with pytest.raises(SystemExit):
            run_connector_preflight()

        body = self.client.get(reverse("dash:health")).content.decode()

        refused = _row(body, "connector", "acme:messenger")
        assert "Refused" in refused
        assert "missing_scope" in refused
        assert "No problem seen" in _row(body, "connector", "acme:forge")

    def test_each_event_source_shows_whether_it_arrives_by_webhook_or_by_polling(self) -> None:
        self.deliver("push", 101, IncomingEvent.Origin.WEBHOOK)
        self.deliver("note", 303, IncomingEvent.Origin.POLL)

        body = self.client.get(reverse("dash:health")).content.decode()

        assert "webhook" in _row(body, "event-source", "team/p101:push")
        assert "polling" in _row(body, "event-source", "team/p303:note")

    def test_a_failed_read_shows_its_error_and_the_rest_of_the_page_still_renders(self) -> None:
        with patch("teatree.dash.connectors.event_sources", side_effect=DatabaseError):
            response = self.client.get(reverse("dash:health"))

        assert response.status_code == 200
        body = response.content.decode()
        assert "connectors band unavailable" in body
        assert 'id="verdict"' in body

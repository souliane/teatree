"""In stealth a person's request files nothing, and what reports the request says so instead of claiming it filed."""

from unittest.mock import patch

import pytest
from django.core.management.base import CommandError

from teatree.core.issue_writes.issue_origin import asked_by_a_person
from teatree.deployment_mode import MODE_SETTING
from teatree.smoke.smoke_stuck_ticket import file_stuck_ticket
from teatree.smoke.smoke_trigger import start_smoke_run

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("smoke_filing_allowed")]


class _Host:
    forge = "gitlab"

    def __init__(self) -> None:
        self.created_in: list[str] = []

    def create_issue(self, *, repo: str, **_: object) -> dict[str, str]:
        self.created_in.append(repo)
        return {"web_url": f"https://example.test/{repo}/-/issues/1"}


@pytest.fixture(autouse=True)
def _personal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MODE_SETTING, "personal")


class TestStealthSmokeFiling:
    def test_an_admins_fix_ticket_is_not_reported_as_filed(self) -> None:
        host = _Host()
        stuck = {"run": "7", "error": "the model route refused the run", "url": "https://example.test/7"}

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            filed = file_stuck_ticket(stuck)

        assert (filed, host.created_in) == (False, [])

    def test_a_started_run_names_stealth_as_why_nothing_was_filed(self) -> None:
        host = _Host()

        with asked_by_a_person("an admin at the terminal"), pytest.raises(CommandError) as refused:
            start_smoke_run(host, "smoke-box-a-20261208", "box-a")

        assert "stealth" in str(refused.value)
        assert "nobody asked" not in str(refused.value)
        assert host.created_in == []

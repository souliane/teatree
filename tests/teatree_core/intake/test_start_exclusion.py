"""The intake's exclude rule, read again before a held ticket starts, whatever the case or spacing of either label."""

from types import SimpleNamespace

import pytest

from teatree.core.intake import start_exclusion, ticket_assessment_facts
from teatree.core.models import Ticket
from teatree.types import RawAPIDict

_URL = "https://gitlab.com/example-group/app/-/issues/7"


class _Forge:
    def __init__(self, *labels: str) -> None:
        self.labels = labels
        self.reads = 0

    def get_issue(self, url: str) -> RawAPIDict:
        self.reads += 1
        return {"web_url": url, "title": "Export", "state": "opened", "labels": list(self.labels)}


def _excluding(monkeypatch: pytest.MonkeyPatch, forge: _Forge | None, *exclude: str) -> str:
    provider = SimpleNamespace(get_code_host_for_url=lambda _overlay, _url: forge)
    monkeypatch.setattr(ticket_assessment_facts, "get_backend_provider", lambda: provider)
    overlay = SimpleNamespace(config=SimpleNamespace(exclude_labels=list(exclude)))
    monkeypatch.setattr(start_exclusion, "get_overlay", lambda _name: overlay)
    return start_exclusion.excluding_label(Ticket.objects.create(issue_url=_URL))


@pytest.mark.django_db
class TestTheExcludeLabelAHeldTicketCarriesNow:
    def test_a_label_the_overlay_excludes_is_named_as_the_issue_spells_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        found = _excluding(monkeypatch, _Forge("backend", "STATUS::On  Hold"), "Status::on hold")

        assert found == "STATUS::On  Hold"

    def test_an_overlay_that_excludes_nothing_reads_no_issue(self, monkeypatch: pytest.MonkeyPatch) -> None:
        forge = _Forge("Status::on hold")

        assert (_excluding(monkeypatch, forge), forge.reads) == ("", 0)

    def test_a_ticket_of_an_overlay_no_registry_names_is_excluded_by_nothing(self) -> None:
        ticket = Ticket.objects.create(issue_url=_URL, overlay="an-overlay-nobody-installed")

        assert start_exclusion.excluding_label(ticket) == ""

    def test_an_unread_issue_names_no_label(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _excluding(monkeypatch, None, "Status::on hold") == ""

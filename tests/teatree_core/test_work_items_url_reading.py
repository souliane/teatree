import pytest
from django.test import TestCase

from teatree.core.intake.umbrella import umbrella_reason
from teatree.core.models import Ticket
from teatree.core.owner_dm_sweep import subject_closed_locally
from teatree.url_classify import find_forge_urls

HOST = "https://git.example.com/team/project/-/"
WORK_ITEMS_URL = f"{HOST}work_items/12"
FORGE_URLS = [
    f"{HOST}issues/12",
    WORK_ITEMS_URL,
    f"{HOST}merge_requests/3",
    "https://github.com/team/project/pull/4",
    "https://github.com/team/project/issues/5",
]


@pytest.mark.parametrize("url", FORGE_URLS)
def test_every_form_of_a_forge_url_is_found_in_a_sentence(url: str) -> None:
    assert find_forge_urls(f"what happened to {url}?") == [url]


class TestAReaderThatLooksAWorkItemUpByItsUrl(TestCase):
    def test_a_delivered_ticket_closes_the_thread_that_names_its_work_items_url(self) -> None:
        Ticket.objects.create(
            issue_url=WORK_ITEMS_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.DELIVERED
        )

        assert subject_closed_locally(f"what happened to {WORK_ITEMS_URL}?")


def _umbrella_reason(body: str) -> str:
    return umbrella_reason(body=body, labels=frozenset(), umbrella_labels=frozenset())


class TestAnIssueThatListsWorkItemLinks:
    CHECKLIST = f"- [ ] {HOST}work_items/1\n- [ ] {HOST}work_items/2\n"

    def test_a_checklist_of_them_with_no_acceptance_criteria_is_an_umbrella_intake_never_claims(self) -> None:
        assert (
            _umbrella_reason(self.CHECKLIST) == "lists 2 child issues as a checklist and states no acceptance criteria"
        )

    def test_an_acceptance_heading_keeps_it_claimable(self) -> None:
        assert _umbrella_reason(f"{self.CHECKLIST}\n## Acceptance\n- both links resolve\n") == ""

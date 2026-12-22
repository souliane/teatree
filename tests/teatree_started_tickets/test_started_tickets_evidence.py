"""The forge evidence for a started ticket: its flat and factory branches, judged by the commits merged requests carried."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.backends.gitlab.api import ProjectInfo
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.models import Ticket
from teatree.started_tickets.evidence import Answer, forge_finding

_SLUG = "example-group/example-product"
_BRANCHES = {
    "625-": [{"name": "625-old-name", "merged": True, "commit": {"id": "a"}}],
    "factory/625-": [{"name": "factory/625-fix-first-title", "merged": False, "commit": {"id": "tip"}}],
}
_COMMITS = [
    {"id": "c1", "parent_ids": ["p"]},
    {"id": "c2", "parent_ids": ["p"]},
    {"id": "m1", "parent_ids": ["p", "q"]},
]


def _forge(merge_requests_of_c2: list[dict[str, object]]) -> GitLabCodeHost:
    client = MagicMock()
    client.resolve_project.return_value = ProjectInfo(project_id=7, path_with_namespace=_SLUG, short_name="product")
    client.get_json.return_value = {"commits": _COMMITS}

    def paginated(endpoint: str, **_: object) -> list[dict[str, object]]:
        if "/repository/branches" in endpoint:
            return next(
                (found for prefix, found in _BRANCHES.items() if f"%5E{prefix.replace('/', '%2F')}&" in endpoint), []
            )
        return [{"iid": 161, "state": "merged"}] if "/commits/c1/" in endpoint else merge_requests_of_c2

    client.get_json_paginated.side_effect = paginated
    return GitLabCodeHost(client=client)


class TestTheForgeFindingOfAStartedTicket(TestCase):
    def _finding(self, merge_requests_of_c2: list[dict[str, object]]) -> tuple[Answer, str]:
        answer, detail, _asked = self._asked(f"https://gitlab.com/{_SLUG}/-/issues/625", merge_requests_of_c2)
        return answer, detail

    def _asked(self, issue_url: str, merge_requests_of_c2: list[dict[str, object]]) -> tuple[Answer, str, list[str]]:
        ticket = Ticket.objects.create(issue_url=issue_url, repos=[_SLUG], state=Ticket.State.CODED)
        forge = _forge(merge_requests_of_c2)
        with (
            patch("teatree.started_tickets.evidence.get_overlay"),
            patch("teatree.started_tickets.evidence.get_code_host_for_url", return_value=forge) as host_for,
        ):
            finding = forge_finding(ticket)
        asked = [call.args[1] for call in host_for.call_args_list]
        return (
            finding.answer,
            finding.detail,
            [*asked, *(call.args[0] for call in forge.client.resolve_project.call_args_list)],
        )

    def test_an_unmerged_factory_branch_with_a_change_no_merged_request_carried_is_found(self) -> None:
        answer, detail = self._finding([{"iid": 170, "state": "opened"}])
        assert answer is Answer.SHIPPABLE
        assert "factory/625-fix-first-title" in detail

    def test_a_branch_whose_commits_all_merged_through_another_branch_holds_nothing(self) -> None:
        assert self._finding([{"iid": 161, "state": "merged"}]) == (Answer.NOTHING, "")

    def test_a_ticket_filed_in_a_tracker_is_looked_up_in_the_repository_it_works_on_and_never_in_the_tracker(
        self,
    ) -> None:
        answer, detail, asked = self._asked(
            "https://gitlab.com/example-group/tracker/-/issues/625", [{"iid": 170, "state": "opened"}]
        )

        assert answer is Answer.SHIPPABLE
        assert "factory/625-fix-first-title" in detail
        assert asked
        assert all(_SLUG in place and "tracker" not in place for place in asked)

    def test_a_coded_ticket_with_no_repository_recorded_reads_as_unknown_and_never_as_nothing(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/example-group/tracker/-/issues/626", state=Ticket.State.CODED
        )

        finding = forge_finding(ticket)

        assert (finding.answer, finding.detail) == (Answer.UNKNOWN, "no repository is recorded for the ticket")

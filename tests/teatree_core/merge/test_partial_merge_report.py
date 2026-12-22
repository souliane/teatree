import json
from collections.abc import Callable
from io import StringIO
from typing import cast
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.backends.errors import IssueNotFoundError
from teatree.backends.gitlab import client as gitlab_client
from teatree.core.models import PullRequest, Ticket
from teatree.utils.run import CommandFailedError
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.teatree_core.merge.partial_merge_helpers import PrBodiesClient, merged_pr, merged_ticket, pr_bodies

type _Report = dict[str, list[dict[str, object]]]


def _part_of(issue: int) -> str:
    return f"Part of #{issue}\n\nUnmet: finish the report\nRemaining after this PR: wire the docs\n"


def _report(
    *args: str, client: GitLabApiStub, issue: Callable[[str], dict[str, str]], stderr: StringIO | None = None
) -> _Report:
    with (
        patch_gitlab(client),
        patch.object(gitlab_client.GitLabCodeHost, "get_issue", side_effect=issue),
    ):
        return cast("_Report", call_command("ticket", "partial-merge-report", *args, stderr=stderr))


def _open_issue(url: str) -> dict[str, str]:
    return {"state": "open", "body": ""}


class TestPartialMergeReport(TestCase):
    def test_lists_open_merged_ticket_when_its_latest_merge_declares_a_remainder(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
            state=Ticket.State.MERGED,
        )
        merged_pr(ticket, 859, minutes_ago=20)
        merged_pr(ticket, 860, minutes_ago=10)

        client = pr_bodies({"859": "Closes #4242", "860": "Part of #4242\n\nUnmet: finish the report"})

        with (
            patch_gitlab(client),
            patch.object(gitlab_client.GitLabCodeHost, "get_issue", return_value={"state": "open", "body": ""}),
        ):
            output = StringIO()
            result = cast(
                "dict[str, list[dict[str, object]]]",
                call_command("ticket", "partial-merge-report", "--json", stdout=output),
            )

        assert result["matches"] == [
            {
                "ticket_id": ticket.pk,
                "state": Ticket.State.MERGED,
                "issue_url": ticket.issue_url,
                "pr_url": "https://gitlab.com/souliane/teatree/-/merge_requests/860",
                "link": "non_closing",
                "unmet": ["finish the report"],
            }
        ]
        assert result["unreadable"] == []
        assert json.loads(output.getvalue()) == result

    def test_closed_issue_is_excluded_and_closing_latest_merge_is_listed(self) -> None:
        closed = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
            state=Ticket.State.MERGED,
        )
        merged_pr(closed, 859, minutes_ago=20)
        completed = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4243",
            state=Ticket.State.MERGED,
        )
        merged_pr(completed, 860, minutes_ago=20)
        merged_pr(completed, 861, minutes_ago=10)

        client = pr_bodies(
            {
                "859": "Part of #4242\n\nUnmet: finish the report",
                "860": "Part of #4242\n\nUnmet: finish the report",
                "861": "Closes #4243",
            },
            closed_by={4243: 861},
        )

        def issue(url: str) -> dict[str, str]:
            return {"state": "closed" if url.endswith("4242") else "open", "body": ""}

        with (
            patch_gitlab(client),
            patch.object(gitlab_client.GitLabCodeHost, "get_issue", side_effect=issue),
        ):
            result = cast("dict[str, list[dict[str, object]]]", call_command("ticket", "partial-merge-report"))

        assert result == {
            "matches": [
                {
                    "ticket_id": completed.pk,
                    "state": Ticket.State.MERGED,
                    "issue_url": completed.issue_url,
                    "pr_url": "https://gitlab.com/souliane/teatree/-/merge_requests/861",
                    "link": "closing",
                    "unmet": [],
                }
            ],
            "unreadable": [],
        }

    def test_lists_part_of_without_declared_remainder_and_unclaimed_issue_boxes(self) -> None:
        bare = merged_ticket(5666, 860)
        boxed = merged_ticket(4795, 861)
        boxed.state = Ticket.State.RETRO_RECORDED
        boxed.save(update_fields=["state"])
        delivered = merged_ticket(6000, 862)
        delivered.state = Ticket.State.DELIVERED
        delivered.save(update_fields=["state"])

        def issue(url: str) -> dict[str, str]:
            body = "## Acceptance\n- [ ] Finish the audit\n- [x] Land the parser"
            return {"state": "open", "body": body if url.endswith("4795") else ""}

        result = _report(
            client=pr_bodies({"860": "Part of #5666", "861": "Part of #4795", "862": "Independent change"}),
            issue=issue,
        )

        assert [(row["ticket_id"], row["state"], row["link"], row["unmet"]) for row in result["matches"]] == [
            (bare.pk, Ticket.State.MERGED, "non_closing", []),
            (boxed.pk, Ticket.State.RETRO_RECORDED, "non_closing", ["Finish the audit"]),
            (delivered.pk, Ticket.State.DELIVERED, "none", []),
        ]

    def test_an_unordered_last_merge_is_reported_as_unreadable(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
            state=Ticket.State.MERGED,
        )
        merged_pr(ticket, 859, minutes_ago=20)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://gitlab.com/souliane/teatree/-/merge_requests/860",
            repo="souliane/teatree",
            iid="860",
            state=PullRequest.State.MERGED,
        )

        result = cast("dict[str, list[dict[str, object]]]", call_command("ticket", "partial-merge-report"))

        assert result == {
            "matches": [],
            "unreadable": [{"ticket_id": ticket.pk, "reason": "last merged pull request unknown"}],
        }

    def test_a_ticket_without_a_merged_pull_request_is_unreadable(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
            state=Ticket.State.MERGED,
        )

        result = cast("_Report", call_command("ticket", "partial-merge-report"))

        assert result == {
            "matches": [],
            "unreadable": [{"ticket_id": ticket.pk, "reason": "last merged pull request unknown"}],
        }

    def test_a_forge_error_on_one_ticket_is_one_unreadable_row_not_a_failed_report(self) -> None:
        missing = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4241",
            state=Ticket.State.MERGED,
        )
        merged_pr(missing, 858, minutes_ago=30)
        failing = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4242",
            state=Ticket.State.MERGED,
        )
        merged_pr(failing, 859, minutes_ago=20)
        partial = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://gitlab.com/souliane/teatree/-/issues/4243",
            state=Ticket.State.MERGED,
        )
        merged_pr(partial, 860, minutes_ago=10)

        client = pr_bodies({"858": "", "859": "", "860": "Part of #4243\n\nUnmet: finish the report"})

        def issue(url: str) -> dict[str, str]:
            if url.endswith("4241"):
                raise IssueNotFoundError(url)
            if url.endswith("4242"):
                raise CommandFailedError(["glab", "api", "issues"], 1, "", "boom")
            return {"state": "open", "body": ""}

        with (
            patch_gitlab(client),
            patch.object(gitlab_client.GitLabCodeHost, "get_issue", side_effect=issue),
        ):
            result = cast("dict[str, list[dict[str, object]]]", call_command("ticket", "partial-merge-report"))

        assert result["unreadable"] == [
            {"ticket_id": missing.pk, "reason": "issue unreadable on the forge"},
            {"ticket_id": failing.pk, "reason": "issue unreadable on the forge"},
        ]
        assert [row["ticket_id"] for row in result["matches"]] == [partial.pk]

    def test_an_issue_the_forge_returns_without_a_known_state_is_one_unreadable_row(self) -> None:
        no_state = merged_ticket(4242, 859)
        odd_state = merged_ticket(4243, 860)

        def issue(url: str) -> dict[str, str]:
            return {"body": ""} if url.endswith("4242") else {"state": "draft", "body": ""}

        result = _report(client=pr_bodies({"859": _part_of(4242), "860": _part_of(4243)}), issue=issue)

        assert result == {
            "matches": [],
            "unreadable": [
                {"ticket_id": no_state.pk, "reason": "issue state unreadable"},
                {"ticket_id": odd_state.pk, "reason": "issue state unreadable"},
            ],
        }

    def test_a_malformed_issue_response_is_unreadable(self) -> None:
        ticket = merged_ticket(4242, 859)

        with patch.object(gitlab_client.GitLabCodeHost, "get_issue", return_value=None):
            result = cast("_Report", call_command("ticket", "partial-merge-report"))

        assert result["unreadable"] == [{"ticket_id": ticket.pk, "reason": "issue state unreadable"}]

    def test_a_pull_request_body_the_forge_does_not_return_is_one_unreadable_row(self) -> None:
        silent = merged_ticket(4242, 859)
        readable = merged_ticket(4243, 860)
        client = PrBodiesClient({"860": _part_of(4243)}, unreadable=frozenset({"859"}))

        result = _report(client=client, issue=_open_issue)

        assert result["unreadable"] == [{"ticket_id": silent.pk, "reason": "pull request body unreadable"}]
        assert [row["ticket_id"] for row in result["matches"]] == [readable.pk]

    def test_a_pull_request_read_exception_is_an_unreadable_row(self) -> None:
        ticket = merged_ticket(4242, 859)

        with (
            patch.object(gitlab_client.GitLabCodeHost, "get_issue", return_value={"state": "open", "body": ""}),
            patch.object(gitlab_client.GitLabCodeHost, "fetch_pr_message", side_effect=RuntimeError("offline")),
        ):
            result = cast("_Report", call_command("ticket", "partial-merge-report"))

        assert result["unreadable"] == [{"ticket_id": ticket.pk, "reason": "pull request body unreadable"}]

    def test_the_overlay_option_limits_the_report_to_that_overlays_tickets(self) -> None:
        merged_ticket(4242, 859)
        other = merged_ticket(4243, 860, overlay="other-overlay")

        result = _report(
            "--overlay",
            "other-overlay",
            client=pr_bodies({"859": _part_of(4242), "860": _part_of(4243)}),
            issue=_open_issue,
        )

        assert [row["ticket_id"] for row in result["matches"]] == [other.pk]
        assert result["unreadable"] == []

    def test_the_human_output_lists_matches_then_unreadable_tickets(self) -> None:
        unreadable = merged_ticket(4242, 859)
        partial = merged_ticket(4243, 860)
        stderr = StringIO()

        def issue(url: str) -> dict[str, str]:
            return {"body": ""} if url.endswith("4242") else {"state": "open", "body": ""}

        _report(client=pr_bodies({"860": _part_of(4243)}), issue=issue, stderr=stderr)

        pr_url = "https://gitlab.com/souliane/teatree/-/merge_requests/860"
        assert stderr.getvalue().splitlines() == [
            (
                f"ticket {partial.pk} (merged, non_closing) {partial.issue_url} — {pr_url}: "
                "finish the report, wire the docs"
            ),
            f"ticket {unreadable.pk}: unreadable (issue state unreadable)",
        ]

    def test_the_human_output_says_so_when_no_settled_ticket_has_an_open_issue(self) -> None:
        stderr = StringIO()

        _report(client=pr_bodies({}), issue=_open_issue, stderr=stderr)

        assert stderr.getvalue().strip() == "no settled tickets with an open issue"

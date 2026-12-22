import re
from datetime import timedelta

import httpx
from django.utils import timezone

from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models import Loop, MergeAudit, MergeClear, Mode, ModeOverride, PullRequest, Ticket
from tests._gitlab_merge_stub import GitLabApiStub

_MERGE_REQUEST_PATH = re.compile(r"merge_requests/(\d+)$")


class PrBodiesClient(GitLabApiStub):
    """Answers each merge request's title and description from *bodies*, keyed by its iid."""

    def __init__(
        self,
        bodies: dict[str, str],
        *,
        unreadable: frozenset[str] = frozenset(),
        closed_by: dict[int, int] | None = None,
        repo: str = "souliane/teatree",
    ) -> None:
        super().__init__(closed_by=closed_by or {}, closing_repo=repo)
        self.bodies = bodies
        self.unreadable = unreadable
        self.repo = repo

    def get_json(self, endpoint: str) -> object:
        row = super().get_json(endpoint)
        found = _MERGE_REQUEST_PATH.search(endpoint)
        if found is None or not isinstance(row, dict):
            return row
        iid = found.group(1)
        if iid in self.unreadable:
            message = f"merge request {iid} is unreadable"
            raise httpx.ConnectError(message)
        return {
            **row,
            "iid": int(iid),
            "title": "A change",
            "description": self.bodies[iid],
            "web_url": _pr_url(int(iid), self.repo),
        }


def _pr_url(number: int, repo: str = "souliane/teatree") -> str:
    return f"https://gitlab.com/{repo}/-/merge_requests/{number}"


def activate_factory_off() -> None:
    entries = dict.fromkeys(Loop.objects.values_list("name", flat=True), False)
    entries["dispatch"] = False
    Mode.objects.update_or_create(name="off", defaults={"entries": entries})
    ModeOverride.objects.set_override("off", reason="manual group integration")
    resolved = resolve_active_mode()
    assert resolved.name == "off"
    assert not resolved.fail_open
    assert not resolved.state_for("dispatch")


def merged_pr(ticket: Ticket, number: int, *, minutes_ago: int) -> None:
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=_pr_url(number),
        repo="souliane/teatree",
        iid=str(number),
        state=PullRequest.State.MERGED,
    )
    clear = MergeClear.objects.create(
        pr_id=number,
        slug="souliane/teatree",
        host_kind="gitlab",
        reviewed_sha="a" * 40,
        reviewer_identity="independent-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    MergeAudit.objects.create(
        clear=clear,
        merged_sha="b" * 40,
        required_checks_status="green",
        repo_slug="souliane/teatree",
        merged_at=timezone.now() - timedelta(minutes=minutes_ago),
    )


def merged_ticket(issue: int, pr: int, *, overlay: str = "t3-teatree") -> Ticket:
    ticket = Ticket.objects.create(
        overlay=overlay,
        issue_url=f"https://gitlab.com/souliane/teatree/-/issues/{issue}",
        state=Ticket.State.MERGED,
    )
    merged_pr(ticket, pr, minutes_ago=10)
    return ticket


def pr_bodies(bodies: dict[str, str], *, closed_by: dict[int, int] | None = None) -> PrBodiesClient:
    return PrBodiesClient(bodies, closed_by=closed_by)

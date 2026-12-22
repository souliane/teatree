"""Whether a fix round starts on our merge request's head, and why not: the round and the owner's DM ask here."""

from datetime import datetime

from teatree.core.factory.phase_task_mint import has_open_work
from teatree.core.modelkit.fix_round_decision import round_bound
from teatree.core.modelkit.question_card import counted
from teatree.core.models import PullRequest, RedMrFixAttempt, Ticket
from teatree.core.models.ticket_start_record import never_start
from teatree.core.review.approved_head import approved_head_push_refusal
from teatree.utils.url_slug import pr_ref_from_url

FINDINGS_STOP_KEY = "findings_round_stop"


def findings_rounds_spent(ticket: Ticket, pr_url: str, head_sha: str) -> bool:
    """Whether the bound's review-findings rounds ran on *pr_url* since its head last moved past a stop."""
    stop = dict((ticket.extra or {}).get(FINDINGS_STOP_KEY) or {}).get(pr_url) or {}
    if stop and stop.get("head") == head_sha:
        return True
    rounds = RedMrFixAttempt.review_rounds(pr_url)
    if stop:
        rounds = rounds.filter(dispatched_at__gt=datetime.fromisoformat(str(stop["at"])))
    return rounds.count() >= round_bound()


def findings_rounds_stop_reason() -> str:
    return f"{counted(round_bound(), 'review findings round')} ran; none starts again until the head moves"


def fix_round_refusal(ticket: Ticket, *, ci_red: bool) -> str:
    """Why *ticket* takes no fix round now; a red pipeline still fixes an ignored ticket not refused for good."""
    refused = Ticket.released_or_held_states()
    if ci_red and never_start(ticket) is None:
        refused -= {Ticket.State.IGNORED}
    if ticket.role != Ticket.Role.AUTHOR:
        return f"ticket {ticket.pk} reviews it rather than delivers it"
    if ticket.state in refused:
        return f"ticket {ticket.pk} is {ticket.state}"
    if has_open_work(ticket, phase="debugging"):
        return f"a fix is already open on ticket {ticket.pk}"
    return ""


def head_fix_refusal(pr_url: str, head_sha: str, *, blocking: bool = False) -> str:
    """Why no fix may land on *head_sha*; a fix the merge cannot do without is made even on an approved head."""
    return "" if blocking else approved_head_push_refusal(pr_url, head_sha)


def fix_round_owner(pr_url: str) -> Ticket | None:
    """The author ticket a fix round on *pr_url* runs on: its PR row's, else an author row keyed on it."""
    ref = pr_ref_from_url(pr_url)
    owner = None if ref is None else PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=pr_url)
    return owner or Ticket.objects.filter(issue_url=pr_url, role=Ticket.Role.AUTHOR).first()


def held_head_round_refusal(pr_url: str, head_sha: str) -> str:
    """Why a hold on *head_sha* of our merge request asks for no fix round; ``""`` when it asks for one."""
    ticket = fix_round_owner(pr_url)
    if ticket is None:
        return "no ticket of ours owns it yet"
    if refusal := fix_round_refusal(ticket, ci_red=False) or head_fix_refusal(pr_url, head_sha):
        return refusal
    return findings_rounds_stop_reason() if findings_rounds_spent(ticket, pr_url, head_sha) else ""

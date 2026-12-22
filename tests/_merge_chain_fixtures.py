import itertools

from teatree.core.models import CriticVerdict, PlanArtifact, Ticket
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.merge_critic.critic_lineage import MergeLineage, demanded_findings

CRITIC = "critic-agent-7"
_ticket_numbers = itertools.count(1)
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="a merge chain"),
    integration_seams=AdequacySection(none_reason="fixture has no external seams"),
    edge_cases=AdequacySection(none_reason="fixture has no additional cases"),
    test_strategy=AdequacySection(content="run the fixture"),
    acceptance_criteria=AdequacySection(none_reason="fixture has no rubric"),
)


def planned_ticket(state: str = Ticket.State.REVIEW_REQUESTED, *, planned: bool = True) -> Ticket:
    ticket = Ticket.objects.create(
        issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        state=state,
        short_description="The widget rollout plan",
    )
    if planned:
        record_plan(ticket)
    return ticket


def record_plan(ticket: Ticket) -> None:
    PlanArtifact.record(ticket=ticket, plan_text="Plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)


def merge_verdict(ticket: Ticket, head: str, **items: str) -> CriticVerdict:
    """A recorded merge verdict at *head*: slug=citation passes, slug="FAIL: citation" fails.

    Core refuses a verdict at a new head that leaves a previous finding unresolved, so each one is resolved here.
    """
    previous = MergeLineage.read(ticket, head).previous()
    prior = {item.slug: findings for item, findings in demanded_findings(previous)} if previous is not None else {}
    judged = []
    for slug, text in items.items():
        failed = text.startswith("FAIL: ")
        item = {"slug": slug, "status": "fail" if failed else "pass", "citation": text.removeprefix("FAIL: ")}
        resolutions = [
            {"finding_id": finding, "status": "not_fixed" if failed else "fixed", "citation": "tests/t.py:1"}
            for finding in prior.get(slug, ())
        ]
        judged.append({**item, "resolutions": resolutions} if resolutions else item)
    return CriticVerdict.record_from_envelope(
        ticket=ticket, transition="merge", head_sha=head, envelope={"grader_identity": CRITIC, "items": judged}
    )

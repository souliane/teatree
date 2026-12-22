"""The health findings of refused admin posts: one per producer and broken rule, closed when that producer delivers."""

from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models.known_issue import KnownIssue

if TYPE_CHECKING:
    from teatree.core.owner_dm.admin_post_contract import Problem

REFUSED_KIND = "admin_post_refused"


def record_refusal(producer: str, found: "list[Problem]") -> None:
    for rule in dict.fromkeys(problem.rule for problem in found):
        details = "; ".join(problem.detail for problem in found if problem.rule is rule)
        KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint=f"{REFUSED_KIND}:{producer}:{rule.name.lower()}",
                severity=KnownIssue.Severity.WARNING,
                kind=REFUSED_KIND,
                summary=f"{producer} tried to send an admin a message that breaks the rule '{rule}': {details}",
            )
        )


def clear_refusals(producer: str) -> int:
    refused = KnownIssue.objects.open().filter(kind=REFUSED_KIND, fingerprint__startswith=f"{REFUSED_KIND}:{producer}:")
    return refused.update(resolved_at=timezone.now()) if refused.exists() else 0

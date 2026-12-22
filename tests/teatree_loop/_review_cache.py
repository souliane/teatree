"""Set up an observed review (its head and the forge's review state) for scanner tests."""

from teatree.core.models import Ticket


def seed_review_state(*, url: str, sha: str, state: str) -> None:
    ticket, _ = Ticket.objects.get_or_create(role="reviewer", issue_url=url, defaults={"overlay": ""})
    ticket.merge_extra(set_keys={"reviewed_sha": sha, "last_review_state": state})

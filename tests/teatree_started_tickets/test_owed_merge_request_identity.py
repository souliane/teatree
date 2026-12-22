"""Known refusal repositories keep their identity when shared branch aliases move."""

import pytest

from teatree.core.merge.pr_url_record import record_pr_url
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import asks, owed_merge_request
from teatree.utils.pr_branch_index import repository_branch_key

_BRANCH = "shared-change"
_REPO = "https://gitlab.example/acme/backend.git"
_URL = "https://gitlab.example/acme/backend/-/merge_requests/7"
_OTHER = "https://gitlab.example/acme/service/-/merge_requests/8"


def _card(ticket: Ticket, *, scoped: bool) -> DeferredQuestion:
    evidence = {"refused_branches": [_BRANCH]}
    if scoped:
        evidence["refused_repository_branches"] = [[_REPO, _BRANCH]]
    return DeferredQuestion.objects.create(
        question="Open this merge request again?",
        dedupe_marker=f"{asks.ASK_PREFIX}{ticket.pk}:owed-merge-request",
        evidence=evidence,
    )


@pytest.mark.django_db
class TestKnownRepositoryRefusalCards:
    def test_verification_retires_each_stored_spelling_of_the_pending_request(self) -> None:
        old_key = f"gitlab.example/%61cme/backend::{_BRANCH}"
        sibling_key = repository_branch_key(_OTHER, _BRANCH)
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            extra={"unverified_pr_by_branch": {old_key: _URL, _BRANCH: _OTHER}},
        )

        record_pr_url(ticket, _URL, _BRANCH)

        ticket.refresh_from_db()
        assert ticket.extra["unverified_pr_by_branch"] == {sibling_key: _OTHER}

    @pytest.mark.parametrize("scoped", [True, False])
    def test_a_qualified_only_surviving_sibling_resolves_only_a_scoped_card(self, *, scoped: bool) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state="work_started")
        record_pr_url(ticket, _URL, _BRANCH)
        record_pr_url(ticket, _OTHER, _BRANCH)
        ticket.merge_extra(
            pop_keys=[("pr_url_by_branch", _BRANCH), ("pr_url_by_branch", repository_branch_key(_OTHER, _BRANCH))]
        )
        card = _card(ticket, scoped=scoped)
        ticket.refresh_from_db()
        assert (ticket.extra["pr_url_by_branch"]) == {repository_branch_key(_URL, _BRANCH): _URL}

        owed_merge_request.close_overtaken(lambda _ticket: True)

        card.refresh_from_db()
        assert bool(card.dismissed_at) is scoped

    @pytest.mark.parametrize(
        ("scoped", "url", "closed"), [(True, _OTHER, False), (True, _URL, True), (False, _OTHER, True)]
    )
    def test_new_repository_facts_and_legacy_branch_only_facts_keep_their_contracts(
        self, *, scoped: bool, url: str, closed: bool
    ) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state="work_started")
        record_pr_url(ticket, url, _BRANCH)
        card = _card(ticket, scoped=scoped)

        owed_merge_request.close_overtaken(lambda _ticket: True)

        card.refresh_from_db()
        assert bool(card.dismissed_at) is closed

    def test_the_public_refusal_producer_retains_the_repository_it_was_given(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state="work_started")
        repository = "https://unconfigured.invalid/acme/backend.git"
        opened = owed_merge_request.open_owed(ticket, ((repository, _BRANCH),), title="fix: retain the repository")
        assert opened.refused

        card = owed_merge_request.ask_over_refusal(ticket, opened)

        assert card.evidence.get("refused_repository_branches") == [[repository, _BRANCH]]
        assert card.evidence["refused_branches"] == [_BRANCH]

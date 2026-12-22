"""The live forge state of the PR a reviewer ticket reviews, registered for the model layer.

``teatree.core.models`` cannot import the backend registry or the overlay loader, so
``populate_model_registries`` registers :func:`read_pr_open_state` and
:func:`read_admission_facts` as resolvers and the review mint fetches them by name.
"""

import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from django.db.models import Q

from teatree.config import get_effective_settings
from teatree.core.backend_protocols import CodeHostBackend, PrOpenState
from teatree.core.backend_registry import get_backend_provider
from teatree.core.gates.review_request_guard import canonical_mr_url
from teatree.core.intake.forge_payload import author_of
from teatree.core.modelkit.answer_text import bare_answer, option_label
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.modelkit.merge_order import named_links, review_clauses
from teatree.core.modelkit.review_origin import classed_as_own_request
from teatree.core.modelkit.review_state import head_moved_past_review, reviewed_head
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.newest_task import newest_review_run
from teatree.core.models.review_assignment import ReviewAssignment
from teatree.core.models.task_cancel_source import owner_stopped_at
from teatree.core.models.ticket_review_admission import (
    DIRECT,
    MANUAL,
    ORIGIN_KEY,
    STOPPED_REASON,
    AdmissionFacts,
    colleague_review_held_by_posture,
    daily_slot_open,
)
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.review.forge_actors import is_listed_renovate_login
from teatree.core.review.mr_state_question import mr_state_marker
from teatree.core.review.pristine import Refusal, pristine_skip_reason, started_review_skip_reason
from teatree.core.review.review_exclusion import exclusion_reason
from teatree.core.review.started_review import admitted_at
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.deployment_mode import holds
from teatree.pickup_window import PUSH_UNREADABLE, outside_pickup_window
from teatree.types import RawAPIDict, ts_seconds
from teatree.url_classify import find_merge_requests, find_pr_urls
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from teatree.core.models.ticket import Ticket
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)

RENOVATE = "a Renovate merge request is reviewed in its own lane"


def read_pr_open_state(ticket: "Ticket") -> PrOpenState:
    """One bounded forge read; every failure is ``UNKNOWN``, which the caller treats as not-open."""
    try:
        host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), ticket.issue_url)
        if host is None:
            return PrOpenState.UNKNOWN
        return host.get_pr_open_state(pr_url=ticket.issue_url)
    except Exception:
        logger.warning("Could not read PR state for %s", ticket.issue_url, exc_info=True)
        return PrOpenState.UNKNOWN


def read_admission_facts(ticket: "Ticket") -> AdmissionFacts:
    """Everything an automatic colleague review needs from outside the database, read before the write window.

    Cheapest first, and each step stops the ones after it: the class of the request (:func:`_classified_facts`),
    a review already admitted at the live head (:func:`_continuing_facts`, outside the cap) or one the factory reviewed
    at another head (:func:`_reviewed_again_facts`, inside it), a full daily cap, and last the pristine reads. A full
    cap skips them, and the facts say so (``checked=False``): a slot that opens before the decision admits nothing on
    those facts. A read that fails is :attr:`Refusal.UNREADABLE`, never an admission.
    """
    try:
        if (classified := _classified_facts(ticket)) is not None:
            return classified
        overlay = get_overlay_for_ticket(ticket)
        provider = get_backend_provider()
        host = provider.get_code_host_for_url(overlay, ticket.issue_url)
        if (continuing := _continuing_facts(ticket, host) or _reviewed_again_facts(ticket, host)) is not None:
            return continuing
        if not daily_slot_open(ticket):
            return AdmissionFacts(checked=False)
        return AdmissionFacts(
            skip_reason=pristine_skip_reason(ticket, host=host, messaging=lambda: provider.get_messaging(overlay))
        )
    except Exception:
        logger.debug("Could not read the admission facts of %s", ticket.issue_url, exc_info=True)
        return AdmissionFacts(skip_reason=Refusal.UNREADABLE)


def _classified_facts(ticket: "Ticket") -> AdmissionFacts | None:
    """The facts of an own, manual or assigned request or of one the posture holds; ``None`` for an automatic one."""
    origin = ticket.extra.get(ORIGIN_KEY)
    if classed_as_own_request(ticket.extra) or _is_own_merge_request(ticket):
        return AdmissionFacts(own=True)
    if blocker := _review_stop_refusal(ticket):
        return AdmissionFacts(refusal=blocker)
    if requested_by_hand(ticket):
        return AdmissionFacts(manual=True)
    held = colleague_review_held_by_posture()
    personal = holds("review_admission")
    assigned = (not personal and origin == DIRECT) or _owner_is_assigned(ticket)
    if assigned is None:
        return AdmissionFacts(held=held, skip_reason=Refusal.UNREADABLE)
    if personal:
        return _personal_admission(ticket, held=held, assigned=assigned)
    return AdmissionFacts(assigned=assigned, held=held) if assigned or held else None


def _review_stop_refusal(ticket: "Ticket") -> str:
    try:
        return STOPPED_REASON if stopped_by_the_owner(ticket) else ""
    except Exception:
        logger.debug("Could not read the owner's review stop for %s", ticket.issue_url, exc_info=True)
        return Refusal.UNREADABLE


def stopped_by_the_owner(ticket: "Ticket") -> bool:
    """The owner stopped its newest review run and has made no ask of their own for the review since."""
    run = newest_review_run(ticket)
    if run is None or (stop := owner_stopped_at(run)) is None:
        return False
    return not requested_by_hand(ticket, since=stop)


def _personal_admission(ticket: "Ticket", *, held: bool, assigned: bool) -> AdmissionFacts:
    """A personal instance reviews what asks the owner and every colleague merge request its review channel posts.

    A first review has to be recent and untouched: a person's reaction or reply on its post, or a person's review on
    the forge, means a colleague reviews it; a bot's does not count. One admitted at the live head goes on, and one
    the factory reviewed is reviewed again at a new head. A forge read that fails waits as unreadable.
    """
    if held:
        return AdmissionFacts(assigned=assigned, held=True)
    overlay = get_overlay_for_ticket(ticket)
    host = get_backend_provider().get_code_host_for_url(overlay, ticket.issue_url)
    if (continuing := _continuing_facts(ticket, host)) is not None:
        return replace(continuing, assigned=assigned)
    if not assigned and (left := left_alone(ticket.issue_url, _ownership_facts(ticket, host), overlay)):
        return AdmissionFacts(assigned=assigned, skip_reason=left)
    if (again := _reviewed_again_facts(ticket, host)) is not None:
        return replace(again, assigned=assigned)
    return AdmissionFacts(assigned=assigned, skip_reason=_why_it_waits(ticket, host, overlay))


def _continuing_facts(ticket: "Ticket", host: CodeHostBackend | None) -> AdmissionFacts | None:
    """The facts of a review admitted at the live head, which goes on whoever reacted since; ``None`` for any other."""
    ref = pr_ref_from_url(ticket.issue_url)
    if host is None or ref is None:
        return None
    if not admitted_at(ticket, lambda: host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)):
        return None
    return AdmissionFacts(continuing=True, skip_reason=started_review_skip_reason(ticket, host=host))


def _reviewed_again_facts(ticket: "Ticket", host: CodeHostBackend | None) -> AdmissionFacts | None:
    """A review the factory took on is taken again at a new head, whoever looked at it since, inside the daily cap.

    A personal instance leaves it alone after the pickup window without a push, as it leaves a first review.
    """
    ref = pr_ref_from_url(ticket.issue_url)
    if host is None or ref is None or not reviewed_head(ticket.extra):
        return None
    head = host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)
    if head_sha_unreadable(head, require_commit=True):
        return AdmissionFacts(skip_reason=Refusal.UNREADABLE)
    if not head_moved_past_review(ticket.extra, head):
        return None
    idle = outside_pickup_window(lambda: host.fetch_pr_last_push(slug=ref.slug, pr_id=ref.pr_id))
    if idle == PUSH_UNREADABLE:
        return AdmissionFacts(skip_reason=idle)
    return AdmissionFacts(again=True, skip_reason=idle or started_review_skip_reason(ticket, host=host))


def _ownership_facts(ticket: "Ticket", host: CodeHostBackend | None) -> RawAPIDict:
    ref = pr_ref_from_url(ticket.issue_url)
    return {} if host is None or ref is None else host.fetch_pr_ownership_facts(slug=ref.slug, pr_id=ref.pr_id)


def _why_it_waits(ticket: "Ticket", host: CodeHostBackend | None, overlay: "OverlayBase") -> str:
    ref = pr_ref_from_url(ticket.issue_url)
    if host is None or ref is None:
        return Refusal.UNREADABLE
    if idle := outside_pickup_window(lambda: host.fetch_pr_last_push(slug=ref.slug, pr_id=ref.pr_id)):
        return idle
    return pristine_skip_reason(ticket, host=host, messaging=lambda: get_backend_provider().get_messaging(overlay))


def left_alone(
    url: str, facts: RawAPIDict, overlay: "OverlayBase | None", *, host: CodeHostBackend | None = None
) -> str:
    """Why a request nobody asked the owner for is not reviewed, else ``""``; also at each new head of one reviewed.

    A Renovate merge request has its own lane, and a release or version-pin request is another team's; every other one
    is reviewed, whichever repository or account it comes from. One the forge did not describe waits as unreadable.
    """
    if not facts:
        return Refusal.UNREADABLE
    if is_listed_renovate_login(author_of(facts)):
        return RENOVATE
    return exclusion_reason(overlay, url, facts, host=host)


def _is_own_merge_request(ticket: "Ticket") -> bool:
    """Whether the owner or the factory authored the merge request; an unreadable author counts as not own."""
    try:
        host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), ticket.issue_url)
        if host is None:
            return False
        author = host.get_pr_author(pr_url=ticket.issue_url)
        login = MergeRequestAuthor.our_login(host, ticket.issue_url)
        return MergeRequestAuthor.who_wrote(ticket.issue_url, author, overlay=ticket.overlay, login=login).ours
    except Exception:
        logger.debug("Could not read the author of %s", ticket.issue_url, exc_info=True)
        return False


def requested_by_hand(ticket: "Ticket", *, since: "datetime | None" = None) -> bool:
    """After a stop only the overlay owner's own later message or audited answer counts."""
    asked = ReviewAssignment.objects.filter(mr_url=ticket.issue_url).exclude(trigger=ReviewAssignment.Trigger.ASSIGNED)
    if since is None:
        return (
            ticket.extra.get(ORIGIN_KEY) == MANUAL
            or asked.exists()
            or any(_answer_orders_review(card, ticket.issue_url) for card in _answered_questions(ticket))
        )
    messaging = get_backend_provider().get_messaging(get_overlay_for_ticket(ticket))
    owner = getattr(messaging, "user_id", "")
    if not owner:
        return False
    times = asked.filter(ReviewAssignment.verified_ask(), overlay=ticket.overlay, user_id=owner).values_list(
        "slack_ts", flat=True
    )
    if any(ts_seconds(ts) > since.timestamp() for ts in times):
        return True
    in_overlay = (
        Q(parked_task__ticket__overlay=ticket.overlay)
        | Q(parked_task__isnull=True, task_session__ticket__overlay=ticket.overlay)
        | Q(parked_task__isnull=True, task_session__isnull=True, evidence__private_context__overlay=ticket.overlay)
    )
    answers = _answered_questions(ticket).filter(in_overlay, answered_at__gt=since)
    return any(
        _answer_orders_review(card, ticket.issue_url) and acting_admin_for(card) == f"slack:{owner}" for card in answers
    )


def _answer_orders_review(card: DeferredQuestion, url: str) -> bool:
    question = card.question.strip().removesuffix("?")
    if _orders_this_review(option_label(card.answer_text), url, fallback=question):
        return True
    return bare_answer(card.answer_text) in {"yes", "continue", "resume", "retry"} and (
        _orders_this_review(question, url) or question.casefold() == "continue the review"
    )


def _orders_this_review(text: str, url: str, *, fallback: str = "") -> bool:
    clauses = review_clauses(text)
    if not clauses:
        return False
    expected = canonical_mr_url(url).casefold()
    if find_pr_urls(text):
        return any(canonical_mr_url(link).casefold() == expected for clause in clauses for link in find_pr_urls(clause))
    ref = pr_ref_from_url(url)
    if find_merge_requests(text):
        return ref is not None and any(
            (slug.casefold(), iid) == (ref.slug.casefold(), ref.pr_id)
            for clause in clauses
            for slug, iid in find_merge_requests(clause)
        )
    if named_links(text).iids:
        return ref is not None and any(ref.pr_id in named_links(clause).iids for clause in clauses)
    return not (find_pr_urls(fallback) or named_links(fallback).iids) or _orders_this_review(fallback, url)


def _answered_questions(ticket: "Ticket") -> "QuerySet[DeferredQuestion]":
    about = Q()
    for marker in {mr_state_marker(ticket.issue_url), f"mr-state:{canonical_mr_url(ticket.issue_url)}"}:
        about |= Q(dedupe_marker=marker) | Q(dedupe_marker__startswith=f"{marker}@")
    pk = ticket.pk
    about |= (
        Q(dedupe_marker__startswith=f"repair-stall:{pk}:")
        | Q(dedupe_marker__startswith=f"repair-cap:{pk}:")
        | Q(dedupe_marker=f"stuck-redispatch-halt:{pk}")
        | (
            ~Q(dedupe_marker__startswith="repair-")
            & ~Q(dedupe_marker__startswith="stuck-redispatch-halt:")
            & (Q(parked_task__ticket_id=pk) | Q(parked_task__isnull=True, task_session__ticket_id=pk))
        )
    )
    return DeferredQuestion.objects.filter(
        about,
        answered_at__isnull=False,
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        resolved_via__in=DeferredQuestion.ADMIN_ANSWER_CHANNELS,
    )


def _owner_is_assigned(ticket: "Ticket") -> bool | None:
    """Whether a review channel handed it to the owner, or the forge names an owner alias as reviewer or assignee.

    A review the factory posted under their name does not name them; one they wrote by hand does. ``None`` when the
    forge lookup cannot be read.
    """
    if ReviewAssignment.handed_over(ticket.issue_url):
        return True
    try:
        host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), ticket.issue_url)
        logins = None if host is None else host.get_pr_review_request_logins(pr_url=ticket.issue_url, by_hand=True)
        if logins is None:
            return None
        aliases = {name.casefold() for name in get_effective_settings(ticket.overlay or None).user_identity_aliases}
        return any(login.casefold() in aliases for login in logins)
    except Exception:
        logger.debug("Could not read the review assignments of %s", ticket.issue_url, exc_info=True)
        return None

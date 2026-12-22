"""Durable owner cards for live-post waits."""

import hashlib
import logging
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

from django.db.models import QuerySet

from teatree.core.backend_registry import get_backend_provider
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.live_post_approval import LivePostApproval, canonical_mr_scope
from teatree.core.models.owner_card_subject import merge_request_link, merge_request_subject
from teatree.core.overlay_url import get_overlay_for_url
from teatree.git_sha import is_full_git_sha
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)
LIVE_POST_MARKER_PREFIX = "owner-wait:post:"


def canonical_wait_subject(subject: str) -> str:
    clean = subject.strip()
    if "://" not in clean:
        return clean.rstrip("/")
    parts = urlsplit(clean)
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def _subject_key(subject: str) -> str:
    return hashlib.sha256(canonical_wait_subject(subject).encode()).hexdigest()[:20]


def _post_card(subject: str, about: CardSubject) -> QuestionCard:
    review = f"<{subject}|this review>" if "://" in subject else "this review"
    return QuestionCard(
        decision=AdminDecision.PUBLIC_POST,
        checked=(
            f"A live review comment was requested for {subject}."
            if subject
            else "A live review comment was requested.",
            "The comment text is not included in this notice.",
        ),
        blocker="A colleague-visible post needs your approval.",
        why=f"Only a verified approval message from you can release a live post on {review}.",
        options=(
            CardOption(
                "Approve separately", "Send a separate approval message before any live post.", recommended=True
            ),
            CardOption("Keep it draft", "No live comment will be published from this request."),
        ),
        subject=subject,
        about=about,
    )


def _existing_wait(
    waits: QuerySet[DeferredQuestion], card: QuestionCard, scope: str, *, identified: bool
) -> DeferredQuestion | None:
    if identified:
        chosen = DeferredQuestion.answered_by_admin([option.label for option in card.options])
        answer = waits.filter(pk__in=chosen).order_by("-answered_at", "-pk").first()
        if (
            answer is not None
            and not LivePostApproval.objects.filter(mr_url=scope, consumed_at__gte=answer.answered_at).exists()
        ):
            return answer
    return waits.filter(answered_at__isnull=True, dismissed_at__isnull=True).first()


def _review_head(link: str) -> str:
    if (ref := pr_ref_from_url(link)) is None:
        return ""
    try:
        host = get_backend_provider().get_code_host_for_url(get_overlay_for_url(link), link)
        head = CodeHostQuery(ref, host).live_head_sha().strip().lower() if host is not None else ""
    except Exception:
        logger.warning("Could not read the revision for a live review wait", exc_info=True)
        return ""
    return head if is_full_git_sha(head) else ""


def ask_owner_to_approve_post(mr_url: str, *, review_url: str = "") -> DeferredQuestion | None:
    scope = canonical_mr_scope(mr_url)
    if not scope:
        logger.error("live post card lacks a review subject")
        return None
    if not (link := merge_request_link(mr_url)):
        logger.warning("live post card for %s names no recorded merge request, so it is not raised", mr_url)
        return None
    about = merge_request_subject(link)
    if about.colleague:
        logger.info("live post on %s waits on no owner card: the factory decides a colleague's merge request", mr_url)
        return None
    canonical_link = canonical_wait_subject(link)
    subject = canonical_wait_subject(review_url or link)
    separate_review = subject != canonical_link
    head = "" if separate_review else _review_head(link)
    if head:
        about = merge_request_subject(link, about.title, head=head)
    question = "Will you send a separate approval message before a live review comment?"
    card = _post_card(subject if "://" in (review_url or mr_url) else "", about)
    prefix = f"{LIVE_POST_MARKER_PREFIX}{_subject_key(scope)}:"
    waits = DeferredQuestion.objects.about_merge_request(link).filter(dedupe_marker__startswith=prefix)
    if not separate_review:
        waits = waits.exclude(evidence__has_key="subject") | waits.filter(evidence__subject=subject)
        waits = waits.filter(evidence__about__head=head) if head else waits.exclude(evidence__about__has_key="head")
    else:
        waits = waits.filter(evidence__subject=subject)
    if (existing := _existing_wait(waits, card, scope, identified=bool(head) or separate_review)) is not None:
        return existing
    revision = _subject_key(f"{subject}@{head}" if head else subject)
    try:
        return DeferredQuestion.record(
            question,
            dedupe_marker=f"{prefix}{revision}:{waits.count()}",
            card=card,
        )
    except DeferredQuestionError:
        logger.exception("live post card refused for %s", subject)
        return None


def record_live_post_wait(*, mr_url: str, review_url_supplier: Callable[[], str] | None = None) -> None:
    review_url = ""
    if review_url_supplier is not None:
        try:
            review_url = review_url_supplier()
        except Exception:
            logger.exception("live post could not read the review URL for %s", mr_url)
    try:
        ask_owner_to_approve_post(mr_url, review_url=review_url)
    except Exception:
        logger.exception("live post failed to record an owner card for %s", mr_url)


def settle_live_post_wait(mr_url: str) -> None:
    subject = canonical_mr_scope(mr_url)
    if not subject:
        return
    prefix = f"{LIVE_POST_MARKER_PREFIX}{_subject_key(subject)}:"
    for row in DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=prefix):
        row.mark_stale(f"the live post was approved for {subject}", resolver_id="live_post_approved")

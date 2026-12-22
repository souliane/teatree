import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from io import StringIO

from django.core.management import call_command

from teatree.config import get_effective_settings
from teatree.core.colleague_actions import REVIEW_REQUEST_POST
from teatree.core.gates.review_request_guard import ALREADY_POSTED
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.models import DeferredQuestion
from teatree.core.review.mr_state_question import POST_REVIEW_REQUEST, declines_the_post, owner_answer_at_head
from teatree.core.review.own_review_hold import OWN_TEXT_UNREPAIRED
from teatree.core.review.review_request_waits import QUIET_WAITS
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_payload import head_sha
from teatree.loop.scanners.review_ask_gate import text_repair_signal
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

MAX_FIRST_REQUESTS_PER_TICK = 3
REVIEW_REQUEST_ACTION = REVIEW_REQUEST_POST
POST_ANSWER = POST_REVIEW_REQUEST

#: Refusals no later attempt can lift, so an answer asking for the post is settled by them.
_NEVER_POSTS = frozenset({"factory_reviewed_repo", "foreign_author"})


def posts_first_review_requests(overlay: str) -> bool:
    return overlay == FACTORY_OVERLAY


def _post_review_request(overlay: str, url: str, *, head: str) -> RawAPIDict | None:
    aliases = get_effective_settings(overlay or None).user_identity_aliases
    output = StringIO()
    options = {"--mr-url": url, "--approver": aliases[0] if aliases else "", "--head-sha": head}
    with suppress(SystemExit):
        call_command("review_request_post", *(part for pair in options.items() for part in pair), stdout=output)
    lines = output.getvalue().strip().splitlines()
    try:
        outcome = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        outcome = None
    if not isinstance(outcome, dict) or not outcome.get("action"):
        return None
    logger.info("review request for %s: %s", url, outcome)
    return outcome


@dataclass(slots=True)
class FirstReviewAsks:
    """Post each owed first review request once its gates pass; a refusal waits for a later tick and asks nobody."""

    overlay: str
    posted: int = 0

    @classmethod
    def for_overlay(cls, overlay: str) -> "FirstReviewAsks | None":
        return cls(overlay) if posts_first_review_requests(overlay) else None

    def request(self, *, url: str, pr: RawAPIDict) -> ScanSignal | None:
        """Post the request when its gates pass; the repair of a text the factory could not rewrite, else ``None``."""
        allowed = colleague_action_allowed(REVIEW_REQUEST_ACTION, when_unreadable=False)
        if not allowed or self.posted >= MAX_FIRST_REQUESTS_PER_TICK:
            return None
        head = head_sha(pr)
        try:
            if declines_the_post(owner_answer_at_head(url, head_sha=head)):
                return None
            outcome = _post_review_request(self.overlay, url, head=head)
            if outcome is None:
                logger.warning("first review request for %s: review_request_post gave no readable answer", url)
            elif outcome.get("action") == "post":
                self.posted += 1
            elif outcome.get("reason") == OWN_TEXT_UNREPAIRED:
                detail = str(outcome.get("detail") or "")
                return text_repair_signal(url, head=head, overlay=self.overlay, detail=detail, listing=pr)
            elif outcome.get("action") == "refused" and outcome.get("reason") not in QUIET_WAITS:
                logger.warning("first review request for %s was refused (%s); it is tried again", url, outcome)
        except Exception:
            logger.warning("first review request for %s raised, so it is tried again next tick", url, exc_info=True)
        return None


def _answered_url(row: DeferredQuestion) -> str:
    about = CardSubject.from_evidence(row.evidence.get("about")) if isinstance(row.evidence, dict) else None
    url = about.url if about is not None else row.question.partition("<")[2].partition("|")[0]
    return url if url.startswith(("https://", "http://")) else ""


def apply_post_answer(row: DeferredQuestion) -> bool:
    """Send the review request a recorded post answer asked for; ``True`` once nothing is left owed."""
    if row.audience != DeferredQuestion.Audience.ADMIN_QUESTION or not row.answered_on_owner_channel:
        return False
    if declines_the_post(row):
        return True
    if not (url := _answered_url(row)):
        logger.warning("answer %s asks for a review request but names no merge request", row.pk)
        return False
    return colleague_action_allowed(REVIEW_REQUEST_ACTION, when_unreadable=False) and _post_at_live_head(url)


def _post_at_live_head(url: str) -> bool:
    detail = GitLabMergeRequest.for_url(url).detail()
    if detail.get("state") in {"merged", "closed"}:
        return True
    if detail.get("state") != "opened":
        logger.warning("the state of %s could not be read; its answered review request waits", url)
        return False
    head = str(detail.get("sha") or "")
    outcome = _post_review_request(FACTORY_OVERLAY, url, head=head) if head else None
    if outcome is None:
        return False
    reason = outcome.get("reason")
    return outcome.get("action") == "post" or reason == ALREADY_POSTED or reason in _NEVER_POSTS

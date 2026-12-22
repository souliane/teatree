"""The code review note a merge waits for: queued once per merge request, whether or not a ticket owns it."""

import logging

from django.tasks import task

from teatree.core.admission.dispatch_mask import job_outstanding
from teatree.core.models import PullRequest
from teatree.core.review.code_review_wording import CODE_REVIEW
from teatree.core.review.self_review_note import publish_self_review_note
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


@task()
def publish_owed_note(pr_url: str) -> str:
    """Post the note *pr_url*'s live head owes, with its ticket's review evidence when a ticket owns it."""
    ref = pr_ref_from_url(pr_url)
    ticket = PullRequest.objects.owning_ticket(slug=ref.slug, pr_id=ref.pr_id, pr_url=pr_url) if ref else None
    return publish_self_review_note(ticket, pr_url)


def queue_owed_note(pr_url: str) -> bool:
    """Whether the note *pr_url* owes is on its way: already queued, or queued now. A refused post is queued again."""
    if job_outstanding(publish_owed_note.module_path, pr_url):
        return True
    try:
        publish_owed_note.enqueue(pr_url)
    except Exception:
        logger.exception("Could not queue the %s note %s owes", CODE_REVIEW, pr_url)
        return False
    return True

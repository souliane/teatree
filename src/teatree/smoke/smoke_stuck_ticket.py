"""The fix ticket an admin asks for on a stuck smoke run's card, filed in the factory's own repository."""

import logging
from collections.abc import Mapping
from contextlib import AbstractContextManager

from teatree.core.issue_writes.issue_origin import asked_by_a_person
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.repos import declared_repos
from teatree.smoke.smoke_blockers import fix_line
from teatree.smoke.smoke_ticket import file_issue, unfiled_reason
from teatree.utils.command_redaction import scrub

logger = logging.getLogger(__name__)


def _admin_answer(stuck: Mapping[str, str]) -> AbstractContextManager[None]:
    return asked_by_a_person(f"an admin's answer on smoke run {stuck['run']}")


def can_file_stuck_ticket(stuck: Mapping[str, str]) -> bool:
    """Whether choosing the fix ticket would let it be filed in the factory's own repository."""
    repo = declared_repos().factory_project
    with _admin_answer(stuck):
        return bool(repo) and not unfiled_reason(repo)


def file_stuck_ticket(stuck: dict[str, str]) -> bool:
    """File it for the admin who chose it, its text through the credential scrub; ``False`` when nothing was filed."""
    from teatree.core.forge_host_factory import code_host_serving

    if not (repo := declared_repos().factory_project):
        logger.warning("no factory repository is declared, so the ticket for smoke run %s was not filed", stuck["run"])
        return False
    host = code_host_serving(repo, FACTORY_OVERLAY)
    if host is None:
        logger.warning("no code host, so the ticket for smoke run %s was not filed", stuck["run"])
        return False
    body = (
        f"The factory smoke run {stuck['run']} is stuck: {stuck['error']}\n\nThe run: {stuck['url']}\n"
        f"What is known: {fix_line(stuck['error'])}"
    )
    with _admin_answer(stuck):
        return bool(file_issue(host, f"Factory smoke run {stuck['run']} is stuck", scrub(body), []))

"""Forge-bound owner-merge evidence for the delivered-time rubric gate."""

import logging
from typing import TYPE_CHECKING

from teatree.config import get_effective_settings
from teatree.core.gates.merge_evidence_gate import has_merge_audit_evidence, recorded_forge_merge_ref
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.merge.forge_merge_record import ForgeMerge
from teatree.core.models import PullRequest

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)


def record_forge_merger(ticket: "Ticket") -> None:
    if has_merge_audit_evidence(ticket):
        return
    ref = recorded_forge_merge_ref(ticket)
    recorded = ForgeMerge.recorded(ticket)
    if ref is None or recorded is None or recorded.merged_by.strip():
        return
    sha = recorded.merged_sha
    try:
        login = CodeHostQuery.for_ref(ref).pr_merge_state().merger_at(sha)
    except Exception:
        logger.warning("Could not read forge merger for ticket %s", ticket.pk, exc_info=True)
        return
    if not login:
        return
    ForgeMerge(ref, sha, merged_by=login).record_on(ticket)


def owner_merger_login(ticket: "Ticket") -> str | None:
    recorded = ForgeMerge.recorded(ticket)
    if recorded is None or not (login := recorded.merged_by.strip()):
        return None
    if has_merge_audit_evidence(ticket) or recorded_forge_merge_ref(ticket) is None:
        return None
    if PullRequest.objects.filter(ticket=ticket).live().exists():
        return None
    try:
        aliases = get_effective_settings(ticket.overlay or None).user_identity_aliases
    except (TypeError, ValueError):
        logger.warning("Could not read owner aliases for ticket %s", ticket.pk, exc_info=True)
        return None
    normalized = {alias.strip().casefold() for alias in aliases if isinstance(alias, str) and alias.strip()}
    return login if login.casefold() in normalized else None

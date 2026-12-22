"""What PR creation checks on a PR's text and spec before the forge create, and the rubric row a RULES.md edit owes."""

import logging

from teatree.core.backend_protocols import PullRequestSpec
from teatree.core.gates.privacy_gate import refusal_for_pr_generic_findings
from teatree.core.models import Rubric, Ticket
from teatree.core.publishing.deferral import deferral_refusal
from teatree.core.publishing.owner_words import owner_words_verdict, paraphrase_instruction
from teatree.core.send_proxy import forge_from_url
from teatree.hooks import verbatim_paste
from teatree.quality.rule_clauses import RUBRIC_ROW, RulesDiff, rules_diff
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.url_slug import PlaceholderLink

logger = logging.getLogger(__name__)


def _rules_diff(spec: PullRequestSpec) -> RulesDiff | None:
    if target := spec.target_branch or default_branch_or_empty(spec.repo):
        try:
            return rules_diff(spec.repo, base=f"origin/{target}", head=spec.branch)
        except (RuntimeError, OSError):
            pass
    logger.warning("could not read the RULES.md diff of %s — the clause check did not run", spec.branch)
    return None


def owner_words_pr_refusal(*, title: str, description: str) -> str | None:
    """Unlike the generic findings, the owner's recorded words are refused on every target, private ones included."""
    if (verdict := owner_words_verdict(f"{title}\n{description}")).outcome != verbatim_paste.REPRODUCED:
        return None
    return f"PR creation refused by the verbatim owner-words check: {paraphrase_instruction(verdict)}"


def deferral_pr_refusal(*, title: str, description: str) -> str | None:
    if (refusal := deferral_refusal(f"{title}\n{description}")) is None:
        return None
    return f"PR creation refused: {refusal}"


def pr_text_refusal(*, title: str, description: str) -> str | None:
    """The refusal every PR-creating route applies to a PR's own words before any forge write."""
    return (
        owner_words_pr_refusal(title=title, description=description)
        or deferral_pr_refusal(title=title, description=description)
        or placeholder_link_refusal(f"{title}\n{description}")
    )


def pr_findings_refusal(*, title: str, description: str, remote: str) -> str | None:
    """The generic findings a PR's text may not carry to *remote* when it is public."""
    return refusal_for_pr_generic_findings(
        title=title, description=description, target_repo=remote, forge=forge_from_url(remote)
    )


def pr_publication_refusal(*, title: str, description: str, remote: str) -> str | None:
    """Every check a PR's text passes before it is published at *remote*: its words, then a public target's findings.

    ``ensure-pr`` applies the two halves apart: a refused wording keeps the PR owed, a finding refuses the push.
    """
    return pr_text_refusal(title=title, description=description) or pr_findings_refusal(
        title=title, description=description, remote=remote
    )


def placeholder_link_refusal(text: str) -> str | None:
    """Refuse a text that cites the internal placeholder link: it opens no page, so it reads as a broken link."""
    if not (link := PlaceholderLink.in_text(text)):
        return None
    return (
        f"the text cites the internal placeholder link {link}, which opens no page; drop it, or cite the real work item"
    )


def pr_creation_refusal(spec: PullRequestSpec, *, remote: str) -> str | None:
    if generic := pr_findings_refusal(title=spec.title, description=spec.description, remote=remote):
        return generic
    diff = _rules_diff(spec)
    return diff.refusal() if diff is not None else None


def seed_rules_rubric_row(ticket: Ticket | None, spec: PullRequestSpec) -> None:
    if ticket is None:
        return
    diff = _rules_diff(spec)
    if diff is not None and diff.touched:
        Rubric.add_criteria(ticket, [RUBRIC_ROW])

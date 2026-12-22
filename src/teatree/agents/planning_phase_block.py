"""The ``PHASE: planning`` return contract: the plan envelope and the live measurement its first criterion asks for."""

from contextlib import suppress

from teatree.config.repos_row import DeclaredReposError
from teatree.core.intake.smoke_repository import is_smoke_run
from teatree.core.intake.ticket_checkout import planning_clones, smoke_planning_target
from teatree.core.models import Ticket
from teatree.core.models.rubric_phase_criteria import LIVE_MEASUREMENT

# Injected into a planning brief: the phase evidence gate
# (``PHASE_REQUIRED_EVIDENCE["planning"]``) refuses a run whose result envelope omits
# ``plan_text``, so the planner MUST place the full plan under that key — not only as
# prose or a PlanArtifact. Symmetric to ``_review_verdict_return_lines`` / the answering
# block (``answering_phase_block``).
_ENVELOPE_LINES: tuple[str, ...] = (
    "",
    "RETURN YOUR PLAN IN THE ENVELOPE (the phase evidence gate refuses a run with no `plan_text`):",
    "your final JSON result MUST carry the full implementation plan under the `plan_text` key:",
    '  "plan_text": "<the complete plan — file-level changes, data model, API contracts, test',
    '                strategy, and the E2E test plan / Acceptance scenarios section when UI-visible>"',
    "A summary-only result with no `plan_text` drops the plan and the phase is refused, wasting the run.",
    "ALSO return `base_sha` and `adequacy` — PlanArtifact.record REFUSES a plan without",
    "them, and the agent lane can only supply them through this envelope:",
    '  "base_sha": "<`git rev-parse origin/<target-branch>` — the full 40-char hex HEAD you planned against>",',
    '  "adequacy": {"design": {"content": "<the approach>"},',
    '               "integration_seams": {"content": ["<registry/contract/sibling path the change touches>"]},',
    '               "edge_cases": {"content": ["<edge case>"]},',
    '               "test_strategy": {"content": "<what proves it, fail-before included>"},',
    '               "acceptance_criteria": {"content": ["<one checkable criterion>"]}}',
    "Every section must be substantive OR carry an explicit reasoned negative instead of `content`",
    '(e.g. {"none_reason": "no seams: single leaf module, no registry touched"}); silence never passes.',
    "`acceptance_criteria` BECOMES the ticket's rubric, which an independent verifier grades before",
    "the ticket can merge or be delivered — so write criteria that can FAIL, never ones satisfied by",
    "inaction, and that can PASS at the PR head: a post-merge obligation (close a superseded PR, a",
    "post-deploy check) is a post-merge plan step, never a criterion.",
    "ALSO return `repos`: the names of the repositories this ticket changes. You decide them from the ticket and the",
    "code, and the project the issue is filed in (a bug tracker, the frontend repository) decides nothing:",
    '  "repos": ["<repository name>", "<another one when the change spans two>"]',
    "Read any repository in its main clone, read-only, to decide; only the ones you name are checked out. A plan",
    "that names none on a ticket with none recorded, or names one the overlay does not declare, is refused.",
    "A repository found to be needed later is added",
    'with `t3 <overlay> workspace ticket <issue-url> --repos <repository> --reason "<why>"`.',
    "ONE TICKET, ONE MR: the plan is ordered work inside one branch and one MR per repository, with as few",
    "commits as possible (ideally one). Never plan phases, stacked MRs, a 'part 2' or a follow-up MR; a ticket",
    "too large for one MR is refined at intake, not split here.",
)


_LIVE_MEASUREMENT_LINES: tuple[str, ...] = (
    "",
    f"EVERY RUBRIC STARTS WITH THIS CRITERION: {LIVE_MEASUREMENT}.",
    "It grades the plan, so a plan without the measurement fails at review and only a newer plan can lift that.",
    "The criterion does not apply to a change whose pull request touches only test files.",
    "Every other change cites one in `plan_text`, naming the venue, the time and what was read.",
)
_VENUE_LINES: tuple[str, ...] = (
    "You take it now, while you plan: with a read-only command you have (the forge read, the deployed environment,",
    "an error tracker scoped to the organisation), read the live system the change touches and quote the result.",
    "The forge counts as a venue when the change is about the pull request itself.",
)


def planning_return_lines(ticket: Ticket) -> tuple[str, ...]:
    clones = tuple(f"  {name}: {path}" for name, path in planning_clones(ticket).items())
    where = ("", "The main clones, each on a remote-tracking `origin/<target-branch>`:", *clones) if clones else ()
    lines = (*_ENVELOPE_LINES, *where, *_LIVE_MEASUREMENT_LINES, *_VENUE_LINES)
    if is_smoke_run(ticket):
        with suppress(DeclaredReposError):
            if target := smoke_planning_target(ticket, allow_clone=True):
                return (*lines, f"Use the smoke repository's verified target head {target.head} as the plan base.")
    return lines

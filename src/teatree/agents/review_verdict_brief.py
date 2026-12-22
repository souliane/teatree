"""The verdict-return directive of a verdict-recording review brief.

A reviewer returns its verdict in the result envelope rather than writing the row itself:
maker≠checker requires a different actor, so the orchestrator records it server-side. The
reviewing phase also owes the rubric grades, the head-mismatch and venue-limit hand-backs.
"""

from teatree.core.gates.integration_review_gate import integration_review_repos
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.modelkit.review_contract import ENVELOPE_FINDINGS_RULE
from teatree.core.models import Task
from teatree.core.models.finding_standard import FINDING_STANDARD, NECESSITY_AND_SCOPE_CHOICES
from teatree.core.models.reviewer_identity import REVIEWER_IDENTITY_INSTRUCTION
from teatree.core.models.rubric_grading_rules import grade_rule_lines
from teatree.core.review.nit_lane import nit_comment_rule_lines

#: Appended when the dispatch named the identity: what the agent must do with it, and the one
#: spelling the orchestrator will still refuse rather than replace.
_ASSIGNED_IDENTITY_LINES: tuple[str, ...] = (
    "Return the ASSIGNED `reviewer_identity` verbatim; omission or respelling is replaced.",
    "A maker/coding/loop identity is refused and records nothing.",
)

_HEAD_MISMATCH_AND_VENUE_LIMIT_LINES: tuple[str, ...] = (
    "A verdict for another head is REFUSED; on checkout mismatch return",
    '  "review_head_mismatch": {"observed_sha": "<40-char SHA>", "reason": "<why>"}',
    "without review_verdict or owner question. Factory retries once at the live head; a repeat records a card.",
    'If CI, tests, or the plan cannot be read here, return "review_venue_limit":',
    '  {"limits": ["<limit>"]} without review_verdict; the factory retries elsewhere.',
    "HOLD needs observed code/check blocker, not a venue limit.",
)


def review_verdict_return_lines(identity: str, *, phase: str = "reviewing") -> tuple[str, ...]:
    """The verdict-return directive; *identity* is the assigned one, ``""`` to self-name.

    An ASSIGNED identity is a literal to copy, so the agent chooses nothing and the value
    the verdict lands under is the dispatch's; without one — a review answerable for
    no pull request — the agent must satisfy the gate's vocabulary itself.
    """
    graded = normalize_phase(phase) in ENVELOPE_VERDICT_PHASES
    return (
        "",
        "RECORD YOUR VERDICT BY RETURNING IT in final JSON; maker≠checker: do NOT try `t3 <overlay> review record`.",
        "The orchestrator records it and releases the review lock:",
        (
            '  "review_verdict": {"verdict": "merge_safe"|"hold"'
            + ('|"unverified"' if identity else "")
            + ', "reviewed_sha": "<full 40-char HEAD SHA>",'
        ),
        f'                     "reviewer_identity": "{identity or REVIEWER_IDENTITY_INSTRUCTION}",',
        '                     "gh_verify_result": "green"|"pending"|"failed",',
        '                     "blast_class": "substrate"|"logic"|"docs",',
        '                     "findings": [{"severity": "...", "kind": "blocking"|"nit"|"note",',
        '                                   "basis": "executed"|"documentation"|"venue_limit",',
        '                              "summary": "...", "file": "...", "line": 0,',
        '                              "subject": "code"|"mr_description"|"commit_message",',
        f"                              {NECESSITY_AND_SCOPE_CHOICES},",
        '                                   "citation": "...", "reproduction": "<run and result, if executed>"}]}',
        FINDING_STANDARD,
        *nit_comment_rule_lines(),
        ENVELOPE_FINDINGS_RULE,
        *(
            (
                "Use unverified with evidence_gaps (ci_unreadable, tests_unavailable, plan_unavailable) "
                + "for unreadable evidence; it cannot clear a merge and re-arms review.",
            )
            if identity
            else ()
        ),
        "Failed check or blocking finding means hold; PASS/LGTM/approve refused.",
        "`reviewed_sha` MUST be the full 40-char SHA you reviewed (`git rev-parse HEAD`):",
        *(
            _HEAD_MISMATCH_AND_VENUE_LIMIT_LINES
            if graded
            else ("A verdict for another head is REFUSED.", "HOLD needs an observed code/check blocker.")
        ),
        "Missing `reviewed_sha` is REFUSED.",
        "Out-of-diff blocking findings are refused without recording.",
        "Branch-only probes may blame main; recheck on the MERGE RESULT.",
        "Use `t3 review merge-tree` (plain directory, never a git worktree),",
        'then add "merge_result_retake": true only if it survives.',
        (
            "No review_verdict fails unless review_venue_limit or review_head_mismatch is returned."
            if graded
            else "No review_verdict fails the run."
        ),
        *(_ASSIGNED_IDENTITY_LINES if identity else ()),
        *(
            (
                *grade_rule_lines(),
                *(
                    ("An unverified verdict may leave criteria ungraded; it never authorizes a merge.",)
                    if identity
                    else ()
                ),
                "FAIL is a finding; no bypass overrides it. do NOT run `ticket rubric-grade`.",
            )
            if graded
            else ()
        ),
    )


def reviewed_heads_brief_lines(task: Task) -> tuple[str, ...]:
    """Give the reviewer the gate's repo names, each available checkout, and a way to inspect the others."""
    ticket = gated_ticket_for_review_task(task) or task.ticket
    required = integration_review_repos(ticket)
    general = "For multi-repo tickets, review the combined diff and list all repos in `integration_review.repos`."
    if not required and ticket.role != ticket.Role.AUTHOR:
        return (general,)

    rows = list(ticket.worktrees.order_by("pk"))
    if not required and len(rows) + len(ticket.repos or ()) <= 1:
        return (general,)
    identity = project_repo_identity_for_ticket(ticket)
    locations = dict.fromkeys(required or map(identity.canonical, identity.distinct(ticket.repos)), "")
    for row in rows:
        name = identity.canonical(row.repo_path)
        if name and (not required or name in locations):
            locations[name] = locations.get(name) or row.worktree_path
    if len(locations) <= 1:
        return (general,)
    if task.ticket_id != ticket.pk:
        for row in task.ticket.worktrees.order_by("pk"):
            name = identity.canonical(row.repo_path)
            if name in locations and row.worktree_path:
                locations[name] = row.worktree_path

    if required:
        named = ", ".join(f"`{repo}`" for repo in required)
        general = (
            f"Review the combined diff of its {len(required)} repos and return `integration_review.repos`: {named}, "
            "with the full head SHA you reviewed in each in `review_verdict.reviewed_heads` (repo to SHA)."
        )
    return (
        general,
        *(f"  {repo}: {path or 'no recorded checkout'}" for repo, path in locations.items()),
        'Add "reviewed_heads": {"<repo>": "<full 40-character SHA inspected>"} to `review_verdict`.',
        (
            "Verify each checkout's HEAD against its proposed change. For a missing or inaccessible checkout, "
            "read the matching merge or pull request's diff and head on the forge. If you cannot inspect that diff "
            "at that head, return `review_venue_limit` naming the repository and the missing evidence."
        ),
    )

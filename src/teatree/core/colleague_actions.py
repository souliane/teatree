"""Every colleague-facing action the factory performs, by name: the vocabulary of a preset's allow-list.

A preset lists the names it allows (:attr:`teatree.core.models.Mode.allowed_actions`);
:data:`ALL_ACTIONS` allows every name, and with it any post made in the owner's name.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass

ALL_ACTIONS = "*"
OWN_MR_REPLIES = "own_mr_replies"
COLLEAGUE_PR_REVIEW = "colleague_pr_review"
REVIEW_REQUEST_POST = "review_request_post"
REVIEW_REQUEST_RESUME_POST = "review_request_resume_post"
REVIEW_NAG_POST = "review_nag_post"
TICKET_NOTE = "ticket_note"
POST_EVIDENCE = "post_evidence"
OWN_MR_MERGE = "own_mr_merge"
MERGE_REACTION = "merge_reaction"
#: The merge reaction on a review-request message for a colleague's merge request.
COLLEAGUE_MERGE_REACTION = "colleague_merge_reaction"
#: A ticket-state reaction on the review message; ours on our own ticket, review on a reviewer ticket.
TRANSITION_REACTION_PREFIX = "transition_reaction:"
OUTCOME_REACTION_PREFIX = "broadcast_outcome_reaction:"
REVIEW_DONE_REACTION = "review_done_reaction"
REVIEW_DONE_REACTION_PREFIX = f"{REVIEW_DONE_REACTION}:"
NOTION_WRITE = "notion_write"

#: The on-behalf actions an author takes on their own merge request; on a PROVED own MR they are ``own_mr_replies``.
AUTHOR_SIDE_ACTIONS: frozenset[str] = frozenset(
    {
        "reply_to_discussion",
        "post_comment",
        "resolve_discussion",
        "post_review_nit",
        "resolve_review_nit",
        "nit_follow_up_labels",
        "nit_follow_up_update",
    }
)


#: The colleague actions that follow up and ship our own open merge request; a shipped mode merging them lists them all.
OWN_MR_ACTIONS: frozenset[str] = frozenset(
    {OWN_MR_REPLIES, OWN_MR_MERGE, REVIEW_REQUEST_POST, REVIEW_REQUEST_RESUME_POST, MERGE_REACTION, POST_EVIDENCE}
)


#: The actions whose text is a review of a merge request: screened once, before it leaves, wherever it is sent from.
REVIEW_TEXT_ACTIONS: frozenset[str] = frozenset(
    {"post_comment", "post_draft_note", "post_review_findings", "post_review_nit"}
)

#: The publishes of a merge request's own title and description, whose template carries a security section.
MERGE_REQUEST_TEXT_ACTIONS: frozenset[str] = frozenset({"publish-pr-body", "publish-pr-title"})

#: On-behalf actions that, on a merge request not proved ours, are part of reviewing it (with the author-side
#: thread actions), decided as ``colleague_pr_review``.
COLLEAGUE_REVIEW_ACTIONS: frozenset[str] = frozenset(
    {"post_comment", "publish_draft_notes", "post_review_findings", COLLEAGUE_MERGE_REACTION}
)
COLLEAGUE_REVIEW_PREFIXES: tuple[str, ...] = (OUTCOME_REACTION_PREFIX,)


@dataclass(frozen=True, slots=True)
class ColleagueAction:
    name: str
    description: str
    loop: str


COLLEAGUE_ACTIONS: tuple[ColleagueAction, ...] = (
    ColleagueAction(REVIEW_REQUEST_POST, "Slack review request for our own merge request", "followup"),
    ColleagueAction(REVIEW_REQUEST_RESUME_POST, "update of our review request after new commits", "followup"),
    ColleagueAction(MERGE_REACTION, "merge, approval or state reaction on our own review-request message", "followup"),
    ColleagueAction(REVIEW_NAG_POST, "review reminder in our review-request thread", "followup"),
    ColleagueAction(
        OWN_MR_REPLIES, "self-review notes, replies, resolved threads and follow-up labels on our own MR", "review"
    ),
    ColleagueAction(COLLEAGUE_PR_REVIEW, "review of a colleague's merge request", "review"),
    ColleagueAction(
        REVIEW_DONE_REACTION,
        "review-done eyes and question on a review request, placed and taken back as the factory's own",
        "review",
    ),
    ColleagueAction(TICKET_NOTE, "status note on a ticket the factory took in, as the factory bot", "tickets"),
    ColleagueAction("ticket_relabel", "presence assignee on a ticket another person filed", "dispatch"),
    ColleagueAction(POST_EVIDENCE, "test-plan and e2e evidence on a merge request", "ship"),
    ColleagueAction(
        OWN_MR_MERGE,
        "follow-up loop merge of our own merge requests (a merge the keystone cleared runs in the ship loop)",
        "followup",
    ),
    ColleagueAction(NOTION_WRITE, "Notion write by an unattended run", "dispatch"),
)

_BY_NAME: dict[str, ColleagueAction] = {action.name: action for action in COLLEAGUE_ACTIONS}


def colleague_action(name: str) -> ColleagueAction | None:
    return _BY_NAME.get(name)


def preset_action_name(action: str, *, own_mr: bool | None) -> str:
    """The allow-list name an on-behalf *action* is decided under."""
    if action.startswith(REVIEW_DONE_REACTION_PREFIX):
        return REVIEW_DONE_REACTION
    if own_mr is True and action in AUTHOR_SIDE_ACTIONS:
        return OWN_MR_REPLIES
    if own_mr is True and action.startswith((TRANSITION_REACTION_PREFIX, OUTCOME_REACTION_PREFIX)):
        return MERGE_REACTION
    if action.startswith(TRANSITION_REACTION_PREFIX):
        return COLLEAGUE_PR_REVIEW
    if own_mr is not True and (
        action in AUTHOR_SIDE_ACTIONS
        or action in COLLEAGUE_REVIEW_ACTIONS
        or action.startswith(COLLEAGUE_REVIEW_PREFIXES)
    ):
        return COLLEAGUE_PR_REVIEW
    return action


def unknown_action_names(names: Iterable[str]) -> list[str]:
    """The names in *names* that are neither a registered action nor :data:`ALL_ACTIONS`."""
    return [name for name in names if name != ALL_ACTIONS and name not in _BY_NAME]


def listed_allows(allowed: Collection[str], action: str) -> bool:
    """Does a list of *allowed* actions let *action* out: every one under ``*``, else a registered action it names."""
    return ALL_ACTIONS in allowed or (action in _BY_NAME and action in allowed)


def allowed_action_names(allowed: Iterable[str]) -> list[str]:
    allowed_set = set(allowed)
    return [action.name for action in COLLEAGUE_ACTIONS if listed_allows(allowed_set, action.name)]


def held_action_names(allowed: Iterable[str]) -> list[str]:
    granted = set(allowed_action_names(allowed))
    return [action.name for action in COLLEAGUE_ACTIONS if action.name not in granted]

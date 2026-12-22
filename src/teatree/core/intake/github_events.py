"""The GitHub events the factory takes, where each carries its time, and the word each is in the reactions' vocabulary.

The reactions are registered once, in GitLab's hook families (``merge_request``, ``issue``, ``pipeline``, ``push``);
:data:`REACTION_WORDS` is the one table that names a GitHub event and action in those words, so no second handler set
exists for GitHub.
"""

from collections.abc import Mapping

type Pair = tuple[str, str]

#: Where each subscribed event says when it happened: a delivery past the replay window is stored as a replay.
TIMESTAMP_PATHS: Mapping[str, tuple[str, str]] = {
    "pull_request": ("pull_request", "updated_at"),
    "pull_request_review": ("review", "submitted_at"),
    "pull_request_review_comment": ("comment", "updated_at"),
    "issue_comment": ("comment", "updated_at"),
    "issues": ("issue", "updated_at"),
    "check_suite": ("check_suite", "updated_at"),
    "push": ("head_commit", "timestamp"),
}
HOOK_EVENTS = tuple(TIMESTAMP_PATHS)
#: The App's lifecycle events; which actions each takes is the installation ledger's (GitHubAppInstallation).
INSTALLATION = "installation"
INSTALLATION_REPOSITORIES = "installation_repositories"
LIFECYCLE_EVENT_NAMES = (INSTALLATION, INSTALLATION_REPOSITORIES)
APP_EVENTS = (*HOOK_EVENTS, *LIFECYCLE_EVENT_NAMES)
#: GitHub's check that a new hook reaches the receiver: answered once its signature holds, never stored.
PING = "ping"

#: A finished suite in the pipeline reaction's words; the reaction judges the live verdict, never this word.
_FINISHED = "success"
REACTION_WORDS: Mapping[Pair, Pair] = {
    ("pull_request", "opened"): ("merge_request", "open"),
    ("pull_request", "reopened"): ("merge_request", "reopen"),
    ("pull_request", "synchronize"): ("merge_request", "update"),
    ("pull_request", "edited"): ("merge_request", "update"),
    ("pull_request", "closed"): ("merge_request", "close"),
    ("pull_request_review", "submitted"): ("merge_request", "approved"),
    ("pull_request_review", "dismissed"): ("merge_request", "unapproved"),
    ("issues", "opened"): ("issue", "open"),
    ("issues", "edited"): ("issue", "update"),
    ("issues", "assigned"): ("issue", "update"),
    ("issues", "unassigned"): ("issue", "update"),
    ("issues", "labeled"): ("issue", "update"),
    ("issues", "unlabeled"): ("issue", "update"),
    ("issues", "closed"): ("issue", "close"),
    ("issues", "reopened"): ("issue", "reopen"),
    ("check_suite", "completed"): ("pipeline", _FINISHED),
    ("push", ""): ("push", ""),
}
#: The events a person or a bot writes text in; the writer is the delivery's ``comment.user``.
COMMENT_EVENTS = ("issue_comment", "pull_request_review_comment")
#: Taken and stored for the record, read by no reaction: each says why.
STORED_WITHOUT_REACTION: Mapping[str, str] = {
    "pull_request_review_comment": "a review comment is read by the review lane from the pull request itself",
    "issue_comment": "a comment is read by the reply and review lanes from the item itself",
}


def github_pairs_for(family: str, actions: frozenset[str]) -> dict[str, frozenset[str]]:
    """The GitHub events, with their actions, that a reaction on *family* and *actions* answers; empty: any action."""
    found: dict[str, set[str]] = {}
    for (event, action), (word, word_action) in REACTION_WORDS.items():
        if word == family and (not actions or word_action in actions):
            found.setdefault(event, set()).add(action)
    return {event: frozenset(taken) if actions else frozenset() for event, taken in found.items()}

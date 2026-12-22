"""Who may post a status or evidence note on an issue: a ticket we filed, or one a recorded owner grant names."""

import os

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.core.self_forge_identities import (
    NOT_SELF_AUTHORED_REASON,
    ExternalIssueRefusedError,
    require_self_authored_issue,
)
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.url_slug import issue_url_forms

ISSUE_NOTE_GATE = "raw_issue_write"
GRANT_ROUTE = (
    f"a status or evidence note on it passes under a recorded owner grant naming the {ISSUE_NOTE_GATE} gate "
    "and this issue's URL"
)


class UngrantedNoteError(ExternalIssueRefusedError):
    """Names the grant route in its text while ``reason`` stays the one the intake callers match on."""

    def __str__(self) -> str:
        card = (
            f"raise the card with --subject-url {self.issue_url} --allows-gate {ISSUE_NOTE_GATE}, "
            "so the owner's reply on Slack records that grant"
        )
        return f"{super().__str__()}; {GRANT_ROUTE}; {card}"


def note_grant(issue_url: str) -> OwnerGrant | None:
    """The recorded owner grant that lets a note be posted on *issue_url*; the writer and the read-back both ask it."""
    return next(
        (found for form in issue_url_forms(issue_url) if (found := OwnerGrant.objects.naming(ISSUE_NOTE_GATE, form))),
        None,
    )


def require_note_authority(*, host: CodeHostBackend, issue_url: str) -> None:
    try:
        require_self_authored_issue(host=host, issue_url=issue_url)
    except ExternalIssueRefusedError as refused:
        if refused.reason != NOT_SELF_AUTHORED_REASON:
            raise
        grant = note_grant(issue_url)
        if grant is None:
            raise UngrantedNoteError(issue_url, refused.author, refused.reason) from refused
        OwnerGrantUse.objects.create(
            grant=grant,
            gate=ISSUE_NOTE_GATE,
            actor=os.environ.get(RUN_TASK_ENV) or "ticket comment",
            subject=issue_url,
            verified=grant.quote_found,
        )

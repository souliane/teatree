"""``t3 <overlay> ticket comment`` — record a note where its purpose belongs.

A lane reads an issue's DESCRIPTION and never its comments, so a requirement
posted as a comment is silently never executed. This command therefore takes an
explicit ``--purpose`` and routes through
:func:`teatree.core.issue_hygiene.record_issue_note`, which decides body-vs-comment
and refuses a ticket the owner, the factory bot, or our own repos' CI workflows did not file.

It lives here as a :class:`NoteCommands` mixin the ``ticket``
:class:`~django_typer.management.TyperCommand` inherits, so the verb mounts
unchanged while its LOC stays out of the (cap-bound) ``ticket.py`` god-module —
the same split as the sibling ``SweepCommands``.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, NoReturn, TypedDict

import typer
from django.utils import timezone
from django_typer.management import TyperCommand, command

from teatree.core.backend_protocols import CodeHostBackend, IssueClose, IssueCloseReason
from teatree.core.issue_hygiene import (
    IssueWriteConflictError,
    SweepCommentRefusedError,
    close_with_rationale,
    record_issue_note,
)
from teatree.core.merge.head_overlap import parse_carries
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.ticket_checkouts import checkout_heads
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.publishing.host import build_publish_host
from teatree.core.publishing.publish import PublishRefusedError
from teatree.core.review.mr_text import MrText, MrTextRefusedError
from teatree.core.review.mr_text_publish import MrTextWriter
from teatree.core.review.mr_text_record import WrittenText
from teatree.core.review.mr_text_refresh import OpenMergeRequest, refresh_mr_text
from teatree.core.review.rubric_regrade import description_hash_of
from teatree.core.runners.ship import ShipWorktreeAmbiguousError, resolve_ship_worktree
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_pr
from teatree.core.send_proxy import OutboundBlockedError
from teatree.utils import git
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.stdin_text import text_or_stdin


class CommentResult(TypedDict, total=False):
    issue_url: str
    comment_id: int
    outcome: str
    purpose: str


class CloseResult(TypedDict):
    issue_url: str
    outcome: str
    reason: str


@dataclass(frozen=True, slots=True)
class ShipCheckout:
    repo_path: str
    branch: str
    head: str
    tree: str


def _ship_checkout(ticket: Ticket) -> ShipCheckout | None:
    """The checkout the ticket ships from, on a branch at a commit; ``None`` when there is none to read."""
    try:
        worktree = resolve_ship_worktree(ticket, ticket.extra or {})
    except ShipWorktreeAmbiguousError:
        return None
    if worktree is None or not worktree.checkout_path:
        return None
    repo = worktree.checkout_path
    branch = git.current_branch(repo=repo)
    head = git.run(repo=repo, args=["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
    tree = git.run(repo=repo, args=["rev-parse", "--verify", "--quiet", "HEAD^{tree}"])
    if branch in {"", git.DETACHED_HEAD} or not head:
        return None
    return ShipCheckout(repo, branch, head, tree)


class PrDescriptionResult(TypedDict):
    ticket_id: int
    pr: str
    digest: str


class NoteCommands(TyperCommand):
    @command(name="pr-description")
    def pr_description(
        self,
        ticket_id: int,
        *,
        body: Annotated[str, typer.Option(help="The description, written from the branch's whole change.")] = "",
        title: Annotated[str, typer.Option(help="The title, written from the branch's whole change.")] = "",
    ) -> PrDescriptionResult:
        """Write the ticket's merge request description (and title) from the branch's whole change, and record it.

        Kept for the checkout's head it was written at, so ``pr create`` opens with it. The ticket's own open merge
        request gets it at once: through the same finish as every factory text when its checkout can be read, as given
        when it cannot. Refused for a merge request the factory did not write and for a text declaring a merge round.
        A failed row that grades the description is regraded because the description changed; no head moves.
        """
        body = text_or_stdin(body)
        self.print_result = False
        text = body.strip()
        ticket = Ticket.objects.filter(pk=ticket_id).first()
        if ticket is None:
            self._refuse_note(f"ticket {ticket_id} does not exist")
        if not text or parse_carries(text):
            self._refuse_note("pass a --body that is not empty and declares no merge round (`publish pr-body` does)")
        checkout = _ship_checkout(ticket)
        if checkout is not None:
            WrittenText.given(title, text, head=checkout.head, tree=checkout.tree).record(ticket, checkout.branch)
        pr = PullRequest.objects.live().filter(ticket=ticket).order_by("-id").first()
        if pr is None:
            if checkout is None:
                self._refuse_note(f"ticket {ticket_id} has no open merge request to edit")
            self.stdout.write(f"  ticket {ticket.pk}: kept for the merge request {checkout.branch} opens with")
            return {"ticket_id": int(ticket.pk), "pr": "", "digest": ""}
        live = self._write_description(ticket, MrText(title, text), pr.url, checkout)
        digest = description_hash_of(live)
        ticket.merge_extra(
            append_to_lists={
                "pr_description_edits": [
                    {
                        "pr": pr.url,
                        "heads": checkout_heads(ticket),
                        "digest": digest,
                        "at": timezone.now().isoformat(),
                        "task": os.environ.get(RUN_TASK_ENV, ""),
                    }
                ]
            }
        )
        self.stdout.write(f"  ticket {ticket.pk}: the description of {pr.url} is replaced, read back and scanned clean")
        return {"ticket_id": int(ticket.pk), "pr": pr.url, "digest": digest}

    def _write_description(self, ticket: Ticket, given: MrText, pr_url: str, checkout: "ShipCheckout | None") -> str:
        host = build_publish_host(pr_url)
        try:
            require_self_authored_pr(host=host.backend, pr_url=pr_url)
            if checkout is None:
                writer = MrTextWriter(pr_url, host, get_overlay_for_ticket(ticket))
                return writer.publish_description(given.description, title=given.title)
            target = OpenMergeRequest(checkout.repo_path, checkout.branch, pr_url)
            refreshed = refresh_mr_text(ticket, target, rewritten=True, host=host)
        except (ExternalIssueRefusedError, PublishRefusedError, MrTextRefusedError) as exc:
            self._refuse_note(str(exc))
        if not refreshed.published:
            self._refuse_note(refreshed.reason)
        return refreshed.published

    @command()
    def comment(
        self,
        issue_url: str,
        *,
        purpose: Annotated[
            str,
            typer.Option(help="Why: requirement, change_request, scope_change, decision, status, or evidence."),
        ] = "",
        body: Annotated[str, typer.Option(help="Note body text.")] = "",
        body_file: Annotated[str, typer.Option(help="Path to a file containing the note body.")] = "",
        sweep_run_id: Annotated[str, typer.Option(help="Active `ticket sweep-begin` run; refuses every comment.")] = "",
    ) -> CommentResult:
        """Record a note on an issue, in the place its ``--purpose`` belongs.

        A requirement, change request, scope change or decision edits the issue
        description. Supply a complete level-two section to revise it by title,
        or plain text to add under the heading for that purpose. Only
        ``status`` and ``evidence`` stay comments, and a sweep refuses even
        those. ``--purpose`` has no default: a caller that has not decided
        whether it is writing the spec or reporting on it has not decided where
        the text belongs.

        Resolves the code host per-URL across all registered overlays, so it
        works for any tracker an overlay is configured for. Only tickets the
        owner, the factory bot, or our own repos' CI workflows filed may be changed.
        """
        body = text_or_stdin(body)
        self.print_result = False
        text = self._note_text(body, body_file)
        host = self._issue_host(issue_url)
        try:
            outcome = record_issue_note(
                host=host,
                issue_url=issue_url,
                purpose=purpose,
                content=text,
                sweep_run_id=sweep_run_id,
            )
        except (
            ValueError,
            ExternalIssueRefusedError,
            IssueWriteConflictError,
            SweepCommentRefusedError,
            OutboundBlockedError,
        ) as exc:
            self._refuse_note(str(exc))
        verb = "appended to the description of" if outcome.kind == "appended" else "commented on"
        self.stdout.write(f"  {verb} {issue_url}")
        return {
            "issue_url": issue_url,
            "outcome": outcome.kind,
            "purpose": outcome.purpose.value,
            "comment_id": outcome.comment_id,
        }

    @command()
    def close(
        self,
        issue_url: str,
        *,
        reason: Annotated[str, typer.Option(help="Why it closes: completed or not_planned.")] = "",
        body: Annotated[str, typer.Option(help="What was done and where, or why nothing will be.")] = "",
        body_file: Annotated[str, typer.Option(help="Path to a file containing that text.")] = "",
        sweep_run_id: Annotated[str, typer.Option(help="Active `ticket sweep-begin` run the close belongs to.")] = "",
    ) -> CloseResult:
        """Close an issue the owner, an admin or the factory bot filed, its reason written into the description.

        The text goes under the one undated "Closed" section of the description and the issue closes with ``--reason``,
        posting no comment. ``completed`` is refused unless a delivered ticket or a merged closing merge request covers
        the issue; a ticket still holding work keeps its issue open; an issue anyone else filed is refused as
        ``external_refused`` and nothing is written. ``--reason`` has no default: a close that has not said why it
        closes has not decided what the tracker should read.
        """
        body = text_or_stdin(body)
        self.print_result = False
        try:
            close_reason = IssueCloseReason(reason)
        except ValueError:
            self._refuse_note("pass --reason completed or not_planned")
        text = self._note_text(body, body_file)
        host = self._issue_host(issue_url)
        try:
            outcome = close_with_rationale(
                host=host,
                issue_url=issue_url,
                close=IssueClose(text, close_reason, action="ticket_close"),
                sweep_run_id=sweep_run_id,
            )
        except (IssueWriteConflictError, OutboundBlockedError) as exc:
            self._refuse_note(str(exc))
        if outcome.kind == "external_refused":
            self._refuse_note(f"external_refused: {issue_url} was not filed by us, so nothing was written")
        self.stdout.write(f"  closed {issue_url} as {close_reason.value}")
        return {"issue_url": issue_url, "outcome": outcome.kind, "reason": close_reason.value}

    def _note_text(self, body: str, body_file: str) -> str:
        text = Path(body_file).read_text(encoding="utf-8") if body_file else body
        if not text:
            self._refuse_note("No note body: pass --body or --body-file")
        return text

    def _issue_host(self, issue_url: str) -> CodeHostBackend:
        from teatree.backends.loader import get_code_host_for_url
        from teatree.core.overlay_loader import get_all_overlays

        host = next(
            (
                found
                for overlay in get_all_overlays().values()
                if (found := get_code_host_for_url(overlay, issue_url)) is not None
            ),
            None,
        )
        if host is None:
            self._refuse_note(f"No code host could be resolved for {issue_url}")
        return host

    def _refuse_note(self, reason: str) -> NoReturn:
        self.stderr.write(f"  refused: {reason}")
        raise SystemExit(1)

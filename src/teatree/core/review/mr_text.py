"""A merge request's title and description, written from its branch's whole change: the one home every opener uses.

The run that ships writes them itself (``ticket pr-description``), from every commit and the full diff since the merge
base with the fetched target. Without its text the factory writes only what it can stand behind: the one commit that
is the whole change, or the list of every commit, and under each section nobody judged, what was read instead of a
default. The run's text counts only for the tree it was written for; a later commit makes the factory's text current.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from teatree.core.gates.pr_creation_refusal import pr_text_refusal
from teatree.core.gates.rubric_gate import more_prs_coming_for, record_more_prs_coming
from teatree.core.intake.close_trailer_scanner import apply_publish_gate
from teatree.core.overlay_loader import get_overlay, get_overlay_for_ticket
from teatree.core.review.branch_change import BranchChange, read_branch_change
from teatree.core.review.issue_line import IssueLine
from teatree.core.review.mr_metadata import (
    STANDARD_SECTIONS,
    append_recorded_visual_qa,
    auto_created_description,
    ensure_standard_body,
    missing_required_sections,
)
from teatree.core.review.mr_text_record import WrittenText
from teatree.core.review.mr_title import (
    PrTitleInputs,
    get_overlay_publish_gates,
    resolve_pr_title,
    sanitize_close_keywords,
    should_close_ticket,
)
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.quality.gate_receipt import append_gate_notice
from teatree.utils import git

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.overlay import OverlayBase

#: A section missing from a text given with no checkout to read: nothing behind it was read.
NO_CHECKOUT_LINE: Final = "Not judged: the text came without this section, and no checkout of the branch was read."


@dataclass(frozen=True, slots=True)
class MrText:
    """A title and description, and the paths of the change they were written for."""

    title: str
    description: str
    paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TextRequest:
    """What a merge request's text is written for: the checkout and branch, its ticket if any, and its overlay."""

    repo_path: str
    branch: str
    ticket: "Ticket | None"
    overlay: "OverlayBase"
    close_ticket: bool
    title_override: str = ""

    @classmethod
    def of(
        cls, repo_path: str, branch: str, ticket: "Ticket | None", *, opening: bool = False, title_override: str = ""
    ) -> "TextRequest":
        """*ticket*'s request for *branch*: its overlay, and the close keyword the work item's scope allows.

        *opening* records the ticket's more-PRs-coming flag as an opener decides; a preview or a refresh reads it.
        """
        overlay = get_overlay_for_ticket(ticket) if ticket is not None else get_overlay()
        close = should_close_ticket(_scope(ticket, opening=opening), setting_enabled=overlay.config.mr_close_ticket)
        return cls(repo_path, branch, ticket, overlay, close, title_override)


def _scope(ticket: "Ticket | None", *, opening: bool) -> Mapping[str, object] | None:
    if ticket is None:
        return None
    if opening:
        return record_more_prs_coming(ticket)
    return {**(ticket.extra or {}), "more_prs_coming": more_prs_coming_for(ticket)}


def _unjudged(change: BranchChange) -> str:
    return f"Not judged when this text was written: it read {change.checked()}. This section needs that diff read."


def _subject(change: BranchChange, held_title: str = "") -> str:
    """One commit is the whole change and names it; several are named by the work item's title, else the first."""
    if len(change.commits) == 1:
        return change.commits[0].subject
    return held_title or next(iter(change.subjects), "")


def _body(change: BranchChange) -> str:
    """One commit's own body; for several, every commit's subject, so no single one stands for the change."""
    if len(change.commits) == 1:
        return change.commits[0].body
    return "\n".join(f"- {subject}" for subject in change.subjects)


def _listed(title: str, change: BranchChange) -> str:
    """The factory's own description: the one commit's body, or every commit's subject, under What."""
    body = _body(change)
    if not body:
        return title
    headed = len(missing_required_sections(body, list(STANDARD_SECTIONS))) < len(STANDARD_SECTIONS)
    return f"{title}\n\n{body}" if headed else f"{title}\n\n## What\n{body}"


def finished_text(request: TextRequest, change: BranchChange, title: str, description: str) -> MrText:
    """The one finish every text gets: close keywords, sections, recorded evidence, overlay's edit, gates, its issue.

    *description* opens with *title*'s line; no path to a merge request skips a step of this.
    """
    ticket, repo_path = request.ticket, request.repo_path
    title = sanitize_close_keywords(title, close_ticket=request.close_ticket)
    description = sanitize_close_keywords(description, close_ticket=request.close_ticket)
    description = ensure_standard_body(
        description, required_sections=request.overlay.get_filled_description_sections(), unjudged=_unjudged(change)
    )
    slug = git.remote_slug(repo=repo_path)
    if ticket is not None:
        description = append_recorded_visual_qa(description, (ticket.extra or {}).get("visual_qa"), repo_path=repo_path)
        description = request.overlay.finalize_description(description, ticket=ticket, repo=slug)
    patterns = get_overlay_publish_gates(ticket.overlay if ticket is not None else "")
    description = apply_publish_gate(description, repo=slug, patterns=patterns)
    if ticket is not None:
        closes = request.close_ticket and not request.overlay.config.forbid_close_keywords
        description = IssueLine(git.remote_url(repo=repo_path), closes, patterns).added_to(description, ticket)
    return MrText(title, append_gate_notice(description, repo_path), change.paths)


class MrTextRefusedError(ValueError):
    """The overlay's check or the PR-text screen refuses a title and description; nothing is published."""


def checked_text(text: MrText, overlay: "OverlayBase", *, repo: str) -> MrText:
    """*text* once the overlay accepts it for *repo* and the PR-text screen does not refuse it."""
    return _screened(text, overlay, repo=repo, published=text)


def checked_title(text: MrText, overlay: "OverlayBase", *, repo: str) -> MrText:
    """*text* once the overlay accepts it for *repo* and the PR-text screen does not refuse its title.

    A review request posts the title beside the link and the configured mention, never the description, whose
    words are screened where the description is written.
    """
    return _screened(text, overlay, repo=repo, published=MrText(text.title, ""))


def _screened(text: MrText, overlay: "OverlayBase", *, repo: str, published: MrText) -> MrText:
    errors = overlay.validate_pr(text.title, text.description, repo=repo)["errors"]
    if refusal := "; ".join(errors) or pr_text_refusal(title=published.title, description=published.description):
        raise MrTextRefusedError(refusal)
    return text


def given_text(overlay: "OverlayBase", *, title: str, description: str) -> MrText:
    """A text written with no checkout to read: its title as line 1 once, then every section the overlay requires."""
    title = title.strip()
    if not title:
        msg = "a merge request's description opens with its title, and no title was given or could be read"
        raise MrTextRefusedError(msg)
    body = WrittenText.given(title, description, head="", tree="").body
    described = ensure_standard_body(
        f"{title}\n\n{body}" if body else title,
        required_sections=overlay.get_filled_description_sections(),
        unjudged=NO_CHECKOUT_LINE,
    )
    return MrText(title, described)


def read_change(request: TextRequest, target: str = "") -> BranchChange:
    target = target or resolve_target_branch(request.ticket, request.repo_path)
    return read_branch_change(request.repo_path, request.branch, target)


def ship_text(request: TextRequest, change: BranchChange | None = None) -> MrText:
    """The title and description the ship opens with; ``pr create --dry-run`` and its checks read the same."""
    ticket = request.ticket
    if ticket is None:
        msg = "a ship's text needs the ticket it ships"
        raise ValueError(msg)
    change = change or read_change(request)
    written = WrittenText.covering(ticket, change)
    subject = (written.title if written else "") or _subject(change, ticket.held_title())
    inputs = PrTitleInputs(
        request.branch,
        subject,
        written.body if written else _body(change),
        title_override=request.title_override or (written.title if written else ""),
    )
    title = resolve_pr_title(request.overlay, ticket, ticket.extra or {}, inputs)
    description = f"{title}\n\n{written.body}" if written and written.body else _listed(title, change)
    return finished_text(request, change, title, description)


def hook_text(request: TextRequest) -> MrText:
    """The no-orphan hook's text: the run's own when it covers the head, else the commits and their provenance."""
    ticket, change = request.ticket, read_change(request)
    title = _subject(change, ticket.held_title() if ticket is not None else "") or f"WIP: {request.branch}"
    if (written := WrittenText.covering(ticket, change)) is not None and written.body:
        title = written.title or title
        return finished_text(request, change, title, f"{title}\n\n{written.body}")
    issue_url = (ticket.issue_url or "") if ticket is not None else ""
    described = auto_created_description(title, _body(change), branch=request.branch, issue_url=issue_url)
    return finished_text(request, change, title, described)


def salvage_text(request: TextRequest, target: str) -> MrText:
    """A salvaged branch's text: its one commit, or its title from the first commit and every commit listed."""
    change = read_change(request, target)
    title = _subject(change) or request.branch
    return finished_text(request, change, title, _listed(title, change))


def whole_change_brief_lines(overlay: "OverlayBase | None") -> tuple[str, ...]:
    """What a run that opens or changes a merge request is told about its title and description."""
    sections = overlay.get_description_section_defaults() if overlay is not None else {}
    named = [*STANDARD_SECTIONS, *sections]
    lines = [
        "MERGE REQUEST TEXT: write the title and description from the branch's whole change, never from one commit.",
        "Fetch the target, then read every commit and the full diff from the merge base with it:",
        "  git fetch origin <target> && base=$(git merge-base origin/<target> HEAD)",
        "  git log --no-merges $base..HEAD && git diff $base HEAD",
        f"Judge every section from that diff: {', '.join(named)}.",
        'Write that a section has nothing ("None", "No behaviour change") only when the whole diff supports it;',
        "for a section you cannot judge, say what you checked instead.",
    ]
    lines += [f"  {name}: when the change has nothing for it, write: {line}" for name, line in sections.items() if line]
    lines += [
        "Record them before `pr create`, and again whenever new commits change what the merge request does:",
        "  t3 <overlay> ticket pr-description <ticket_id> --title '<title>' --body '<description>'",
        "An open merge request gets them at once; `pr create` opens with them while the branch holds that tree.",
    ]
    return tuple(lines)

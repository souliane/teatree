"""An open merge request's title and description written to the forge: the one writer, past the one check."""

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from teatree.core.overlay_loader import get_overlay, get_overlay_for_ticket
from teatree.core.overlays.repo_ownership import owning_overlay_for_repo
from teatree.core.publishing.egress_observer import PreviewedWrite, forge_write_or_preview
from teatree.core.publishing.publish import PublishKind, PublishRequest, publish_text
from teatree.core.review.mr_text import MrText, MrTextRefusedError, checked_text, checked_title, given_text
from teatree.core.review.mr_text_record import WrittenText
from teatree.core.review.mr_title import PrTitleInputs, resolve_pr_title
from teatree.core.send_proxy import forge_from_url
from teatree.utils.pr_branch_index import indexed_branch
from teatree.utils.url_slug import slug_from_issue_or_pr_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.overlay import OverlayBase
    from teatree.core.publishing.host import CodeHostPublishHost


#: The forge write a preview reports for a merge request's title and description.
MR_TEXT_WRITE = "merge_request_text_write"


class MrTextUnreadableError(MrTextRefusedError):
    """The merge request's title and description could not be read, so nothing is checked or written."""


@dataclass(frozen=True, slots=True)
class MrTextWriter:
    """Writes one open merge request's text through *host*, checked by *overlay*'s rules for its repository."""

    pr_url: str
    host: "CodeHostPublishHost"
    overlay: "OverlayBase"

    @classmethod
    def owned(cls, pr_url: str, host: "CodeHostPublishHost", ticket: "Ticket | None" = None) -> "MrTextWriter":
        """The writer checking by *ticket*'s overlay when set, else the repository's owner, else the active one."""
        if ticket is not None and ticket.overlay:
            return cls(pr_url, host, get_overlay_for_ticket(ticket))
        owner = owning_overlay_for_repo(slug_from_issue_or_pr_url(urlparse(pr_url).path), forge=forge_from_url(pr_url))
        return cls(pr_url, host, get_overlay(owner or None))

    @property
    def repo(self) -> str:
        return slug_from_issue_or_pr_url(urlparse(self.pr_url).path)

    def publish(self, text: MrText, *, retitle: bool, closes: tuple[str, ...] = ()) -> str:
        """Write *text* once the overlay accepts it, its title only when *retitle*; the description now live.

        A preview records the write and makes none: the description it would write is returned.
        """
        checked = checked_text(text, self.overlay, repo=self.repo)
        written = forge_write_or_preview(
            self.pr_url, MR_TEXT_WRITE, partial(self._write, checked, retitle=retitle, closes=closes)
        )
        return checked.description if written is PreviewedWrite.PREVIEWED else written

    def _write(self, checked: MrText, *, retitle: bool, closes: tuple[str, ...]) -> str:
        if retitle:
            title = PublishRequest(PublishKind.PR_TITLE, self.pr_url, checked.title)
            publish_text(title, self.host, code_host=self.host.backend)
        body = PublishRequest(PublishKind.PR_BODY, self.pr_url, checked.description, closes=closes)
        return publish_text(body, self.host, code_host=self.host.backend).text

    def publish_description(self, description: str, *, title: str = "", closes: tuple[str, ...] = ()) -> str:
        """Publish *description* under its title, the given one (published too) or else the live one, as line 1."""
        shown = title.strip() or self.host.read_back(PublishKind.PR_TITLE, self.pr_url, "") or ""
        text = given_text(self.overlay, title=shown, description=description)
        return self.publish(text, retitle=bool(title.strip()), closes=closes)

    def publish_title(self, title: str) -> str:
        """Retitle the merge request: the description's first line, the old title, becomes the new one.

        Refused, and nothing written, when the live title and description cannot be read together.
        """
        live = self.live_pair()
        rest = WrittenText.given(live.title, live.description, head="", tree="").body
        return self.publish(given_text(self.overlay, title=title, description=rest), retitle=True)

    def repair(self, ticket: "Ticket | None") -> MrText:
        """The live title and description a review request posts the title of; a failing pair is retitled first.

        The pair passes the overlay's check and the title the PR-text screen. The retitle follows the composer's rule
        for *ticket*, and the pair is read back and checked again after it.
        Raises :class:`MrTextRefusedError` when it cannot be read, or still fails once rewritten.
        """
        live = self.live_pair()
        try:
            return checked_title(live, self.overlay, repo=self.repo)
        except MrTextRefusedError:
            if ticket is None:
                raise
        branch = indexed_branch((ticket.extra or {}).get("pr_url_by_branch"), self.pr_url)
        inputs = PrTitleInputs(branch, live.title, live.description)
        self.publish_title(resolve_pr_title(self.overlay, ticket, ticket.extra or {}, inputs))
        return checked_title(self.live_pair(), self.overlay, repo=self.repo)

    def live_pair(self) -> MrText:
        """The title and description the forge shows now, in one read; refused when they cannot be read."""
        if (message := self.host.read_pr_text(self.pr_url)) is None:
            msg = f"the title and description of {self.pr_url} could not be read, so its check cannot pass"
            raise MrTextUnreadableError(msg)
        return MrText(message.title, message.body)

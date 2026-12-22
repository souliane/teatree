"""How a merge request opens in each repository class: the API hold and the opening push read this one decision."""

from dataclasses import dataclass
from pathlib import Path

from teatree.config.repos_row import RemoteRepository
from teatree.core.push.new_merge_request import NewMergeRequest, new_merge_request
from teatree.core.push.opening_commit import opening_plan
from teatree.forge_writer.owner_request import product_repository_when_read
from teatree.hooks.push_options import OPEN_MR_OPTION


@dataclass(frozen=True, slots=True)
class OpeningPush:
    """What the opening push of a branch carries: its options and the target it merges in first, else why not."""

    options: tuple[str, ...] = ()
    open_url: str = ""
    withheld: str = ""
    merge_from: str = ""


@dataclass(frozen=True, slots=True)
class MergeRequestOpening:
    by_api: bool
    by_push: bool
    held_because: str = ""
    remedy: str = ""

    @property
    def by_push_only(self) -> bool:
        return self.by_push and not self.by_api

    def opening_push(self, checkout: str | Path, opens: str, project: str) -> OpeningPush:
        """How the push of branch *opens* opens its merge request in *project*; the lane and the owed step read it."""
        if not (self.by_push and opens):
            return OpeningPush()
        opening = new_merge_request(str(checkout), opens, pushed_to=RemoteRepository("gitlab", project))
        if opening.open_url or opening.withheld is not None or not opening.target:
            return _not_opened(opening, opens)
        options = _options(opening)
        if not (options and self.by_push_only):
            return OpeningPush(options=options, withheld="" if options else _TEXT_SPANS_LINES)
        plan = opening_plan(str(checkout), opens, opening.target)
        return OpeningPush(options=() if plan.held else options, withheld=plan.held, merge_from=plan.merge_from)


_TEXT_SPANS_LINES = "the merge request title cannot travel as a push option"


def _not_opened(opening: NewMergeRequest, opens: str) -> OpeningPush:
    if opening.open_url:
        return OpeningPush(open_url=opening.open_url)
    if opening.withheld is not None:
        return OpeningPush(withheld=opening.withheld[1])
    return OpeningPush(withheld=f"the default branch of {opens}'s repository cannot be read")


def _options(opening: NewMergeRequest) -> tuple[str, ...]:
    text = opening.text
    # Git refuses a push option that spans lines; GitLab turns a literal \n in the description back into one.
    description = text.description.replace("\r\n", "\n").replace("\n", "\\n")
    options = (
        OPEN_MR_OPTION,
        f"merge_request.target={opening.target}",
        f"merge_request.title={text.title}",
        f"merge_request.description={description}",
    )
    return () if any(char in option for option in options for char in "\r\n\0") else options


_PRODUCT = MergeRequestOpening(
    by_api=False,
    by_push=True,
    held_because=(
        "a product repository's merge request is opened only by a push in the admin's name, never over the API"
    ),
    remedy="held: the ship push of the branch opens its merge request in the admin's name",
)
_OTHER = MergeRequestOpening(by_api=True, by_push=True)
_UNREAD = MergeRequestOpening(
    by_api=False,
    by_push=False,
    held_because="the repository's class cannot be read, so its merge request opens neither over the API nor by push",
    remedy="held: the merge request opens once the repository declarations can be read",
)


def merge_request_opening(repo: str) -> MergeRequestOpening:
    product = product_repository_when_read(repo)
    return _UNREAD if product is None else _PRODUCT if product else _OTHER

"""Post ONE comment — on a page, on one block, or into a discussion — refusing to post the same marker twice.

``t3 notion comments`` reads; this writes, for a run that posts a comment once
and finds it again by its marker.

**Idempotency is the default, not a flag.** The dedup key is the marker the
caller names, found anywhere in a comment — falling back to the comment's whole
text, compared normalised, never as a substring — and a key already present in
the anchor's open discussions (a reply: in its own discussion only) returns
``duplicate`` having written nothing. A caller that genuinely wants a second identical comment asks for it
with ``allow_duplicate``. The safe behaviour is therefore what you get by
forgetting, which is the opposite of a check you must remember to request.

The dedup reads Notion's *unresolved* discussions, which is all the comments
endpoint exposes. A marker whose discussion a human resolved is invisible here
and will be posted again — the honest reading of "resolved": that thread was
handled, so the next run's notification is new information rather than a
duplicate.

**Verification is not optional.** Notion answers ``200`` on the create, so the
poster re-reads the page's discussions and refuses to report success unless the
comment ID, discussion and exact submitted text agree with the stored comment.
"""

import dataclasses
from typing import TypeGuard, cast

from teatree.backends.notion.blocks import literal_rich_text
from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionWriteNotLandedError
from teatree.backends.notion.markdown import rich_text_plain
from teatree.types import RawAPIDict


@dataclasses.dataclass(frozen=True)
class CommentPostResult:
    """What a post did, in the vocabulary a dedup-driven caller branches on."""

    outcome: str
    comment_id: str
    discussion_id: str
    marker: str


@dataclasses.dataclass(frozen=True, slots=True)
class _Destination:
    """Where a comment goes: the object it is anchored on, the API placement, and its discussion when a reply."""

    anchor_id: str
    where: RawAPIDict
    discussion_id: str = ""


class CommentPoster:
    """Post a page comment once per marker, verifying that it landed.

    The dedup is a read of the page's open discussions taken before the create,
    which is the strongest guard the API offers: Notion has neither a
    create-if-absent nor a comment delete, so two writers racing the same marker
    each land a copy.
    """

    def __init__(self, client: NotionClient) -> None:
        self._client = client

    def post(
        self,
        page_id: str,
        body: str,
        *,
        marker: str = "",
        allow_duplicate: bool = False,
        dry_run: bool = False,
    ) -> CommentPostResult:
        destination = _Destination(page_id, {"parent": {"page_id": page_id}})
        return self._post(destination, body, marker=marker, allow_duplicate=allow_duplicate, dry_run=dry_run)

    def post_on_block(self, block_id: str, body: str, *, marker: str = "", dry_run: bool = False) -> CommentPostResult:
        destination = _Destination(block_id, {"parent": {"block_id": block_id}})
        return self._post(destination, body, marker=marker, dry_run=dry_run)

    def reply(
        self, anchor_id: str, discussion_id: str, body: str, *, marker: str = "", dry_run: bool = False
    ) -> CommentPostResult:
        destination = _Destination(anchor_id, {"discussion_id": discussion_id}, discussion_id)
        return self._post(destination, body, marker=marker, dry_run=dry_run)

    def _post(
        self,
        destination: _Destination,
        body: str,
        *,
        marker: str,
        allow_duplicate: bool = False,
        dry_run: bool = False,
    ) -> CommentPostResult:
        text = body.strip()
        if not text:
            msg = "refusing to post an empty comment"
            raise ValueError(msg)
        key = marker or text
        if not allow_duplicate:
            existing = self._matching(destination, marker=marker, text=text)
            if existing is not None:
                return CommentPostResult(
                    outcome="duplicate",
                    comment_id=str(existing.get("id", "")),
                    discussion_id=str(existing.get("discussion_id", "")),
                    marker=key,
                )
        if dry_run:
            self._client.check_writable(destination.anchor_id)
            return CommentPostResult("would post", "", destination.discussion_id, key)
        created = self._client.post_comment(destination.anchor_id, destination.where, literal_rich_text(text))
        return self._verified(destination, created, text=text, key=key)

    def _destination_comments(self, destination: _Destination) -> list[RawAPIDict]:
        return [
            item
            for item in self._client.list_comments(destination.anchor_id)
            if not destination.discussion_id or _same_id(item.get("discussion_id"), destination.discussion_id)
        ]

    def _matching(self, destination: _Destination, *, marker: str, text: str) -> RawAPIDict | None:
        comments = self._destination_comments(destination)
        if marker:
            return next((item for item in comments if marker in comment_text(item)), None)
        wanted = _normalised(text)
        return next((item for item in comments if _normalised(comment_text(item)) == wanted), None)

    def _verified(self, destination: _Destination, created: RawAPIDict, *, text: str, key: str) -> CommentPostResult:
        for item in self._destination_comments(destination):
            comment_id, discussion_id = item.get("id"), item.get("discussion_id")
            if (
                _same_id(comment_id, created.get("id"))
                and _same_id(discussion_id, created.get("discussion_id"))
                and comment_text(item) == text
            ):
                return CommentPostResult("posted", comment_id, discussion_id, key)
        msg = (
            f"could not confirm comment {created.get('id')!r} with the submitted text in its discussion "
            f"on {destination.anchor_id} — treat the write as failed."
        )
        raise NotionWriteNotLandedError(msg)


def _normalised(text: str) -> str:
    return " ".join(text.split()).casefold()


def _same_id(left: object, right: object) -> TypeGuard[str]:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    key = left.replace("-", "").lower()
    return bool(key.strip()) and key == right.replace("-", "").lower()


def comment_text(comment: RawAPIDict) -> str:
    """The bare text of a comment, for matching a marker against it."""
    spans = comment.get("rich_text")
    return rich_text_plain(cast("list[RawAPIDict]", spans)) if isinstance(spans, list) else ""

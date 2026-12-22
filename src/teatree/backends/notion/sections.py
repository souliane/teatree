"""Publish Markdown to the body of one named Notion section.

A toggle heading owns its children. A plain heading owns the following siblings
up to a heading of the same or higher level. Both retain their heading ID.
Matching blocks keep their IDs, and edits to supported leaves update them in
place. The writer verifies the ordered replacement before archiving old blocks.
An open discussion on an old block or its children prevents removal.
"""

import dataclasses
import re
import unicodedata
from collections.abc import Callable
from typing import cast

from teatree.backends.notion.blocks import build_blocks, copyable_blocks, heading_block
from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.discussions import DiscussionEnumerator
from teatree.backends.notion.errors import NotionAmbiguousSectionError, NotionWriteNotLandedError
from teatree.backends.notion.markdown import rich_text_plain
from teatree.backends.notion.section_blocks import BlockAlignment, align_section_blocks, section_block_content
from teatree.types import RawAPIDict

_HEADING_TYPES = ("heading_1", "heading_2", "heading_3")
# Escaped codepoints, not the literal glyphs: hyphen, the U+2010..U+2015 dash
# family (the em dash the canonical heading uses lives here), and the minus sign.
_DASHES = re.compile(r"[-\u2010-\u2015\u2212]")
_ATTRIBUTE_BLOCK = re.compile(r"\s*\{[^}]*\}\s*$")
_WHITESPACE = re.compile(r"\s+")


def normalize_heading(heading: str) -> str:
    """Reduce a heading to the key the owned-section match is made on.

    Drops a leading ``##`` marker, a trailing ``{...}`` attribute block and a
    leading emoji; unifies every dash character; collapses whitespace; lower-cases.
    So ``## 🔧 Garden — planting plan {toggle="true"}`` and the
    plain text Notion returns for that same heading block both reduce to
    ``garden - planting plan`` — which is what makes the heading
    an idempotency key rather than a label.
    """
    text = heading.strip()
    text = re.sub(r"^#{1,6}\s*", "", text)
    text = _ATTRIBUTE_BLOCK.sub("", text)
    text = _DASHES.sub("-", text)
    text = "".join(char for char in text if not _is_pictographic(char))
    return _WHITESPACE.sub(" ", text).strip().lower()


def _is_pictographic(char: str) -> bool:
    # Emoji live in the "So" (symbol, other) category; letters, digits,
    # punctuation and the dashes normalized above all fall outside it.
    return unicodedata.category(char) == "So"


@dataclasses.dataclass(frozen=True)
class ResolvedSection:
    """One located section: its heading block and the exact blocks that are its body.

    *toggle* records which shape it is — a toggle heading owning its body as
    children, or a plain heading followed by sibling blocks — because the append
    target differs (the heading block itself vs. the page) while everything else
    about the write does not.
    """

    heading_id: str
    heading_text: str
    body_block_ids: tuple[str, ...]
    toggle: bool

    @property
    def container_id(self) -> str:
        return self.heading_id if self.toggle else ""


class SectionLocator:
    """Find the single block-range on a page that a set of headings owns.

    *canonical* is the heading a new section is created with. Zero matches means
    "create"; more than one raises
    :class:`~teatree.backends.notion.errors.NotionAmbiguousSectionError` — a duplicate
    means an earlier run already went wrong, and guessing which to keep compounds
    it.
    """

    def __init__(self, client: NotionClient, *, canonical: str) -> None:
        self._client = client
        self.canonical = canonical
        self._canonical_key = normalize_heading(canonical)

    def owns(self, heading_text: str) -> bool:
        key = normalize_heading(heading_text)
        return key == self._canonical_key

    def resolve(self, page_id: str) -> ResolvedSection | None:
        blocks = self._client.list_block_children(page_id)
        matches = [(index, block) for index, block in enumerate(blocks) if self._is_owned_heading(block)]
        if not matches:
            return None
        if len(matches) > 1:
            texts = [heading_plain_text(block) for _, block in matches]
            msg = (
                f"{len(matches)} headings on page {page_id} match the owned section {self.canonical!r}: "
                f"{texts}. A duplicate means an earlier run went wrong — a human decides which to keep. "
                "Nothing was written."
            )
            raise NotionAmbiguousSectionError(msg)
        index, block = matches[0]
        return self._build(block, blocks, index)

    def _build(self, block: RawAPIDict, blocks: list[RawAPIDict], index: int) -> ResolvedSection:
        heading_id = str(block.get("id", ""))
        text = heading_plain_text(block)
        toggle = is_toggle_heading(block)
        if toggle:
            body_ids = tuple(str(child.get("id", "")) for child in self._client.list_block_children(heading_id))
        else:
            body_ids = tuple(str(sibling.get("id", "")) for sibling in _following_body(blocks, index))
        return ResolvedSection(
            heading_id=heading_id,
            heading_text=text,
            body_block_ids=body_ids,
            toggle=toggle,
        )

    def _is_owned_heading(self, block: RawAPIDict) -> bool:
        return heading_level(block) > 0 and self.owns(heading_plain_text(block))


def heading_level(block: RawAPIDict) -> int:
    """Return 1/2/3 for a heading block, 0 for anything else."""
    block_type = str(block.get("type", ""))
    return _HEADING_TYPES.index(block_type) + 1 if block_type in _HEADING_TYPES else 0


def heading_plain_text(block: RawAPIDict) -> str:
    rich_text = _heading_payload(block).get("rich_text")
    return rich_text_plain(cast("list[RawAPIDict]", rich_text)) if isinstance(rich_text, list) else ""


def is_toggle_heading(block: RawAPIDict) -> bool:
    return bool(_heading_payload(block).get("is_toggleable"))


def _heading_payload(block: RawAPIDict) -> RawAPIDict:
    payload = block.get(str(block.get("type", "")))
    return cast("RawAPIDict", payload) if isinstance(payload, dict) else {}


def _following_body(blocks: list[RawAPIDict], index: int) -> list[RawAPIDict]:
    """The sibling blocks a plain heading owns: up to the next same-or-higher heading."""
    level = heading_level(blocks[index])
    body: list[RawAPIDict] = []
    for block in blocks[index + 1 :]:
        next_level = heading_level(block)
        if 0 < next_level <= level:
            break
        body.append(block)
    return body


@dataclasses.dataclass(frozen=True)
class SectionWriteResult:
    """What a write did, in the vocabulary the skills report per section."""

    outcome: str
    heading: str
    blocks_written: int
    blocks_archived: int


class SectionWriter:
    """Publish and verify one section while preserving its existing discussion anchors."""

    def __init__(self, client: NotionClient, locator: SectionLocator) -> None:
        self._client = client
        self._locator = locator

    def create(self, page_id: str, body_markdown: str, *, toggle: bool = True) -> SectionWriteResult:
        """Append the section at the end of the page, with the canonical heading."""
        if self._locator.resolve(page_id) is not None:
            msg = f"Page {page_id} already contains section {self._locator.canonical!r}."
            raise NotionAmbiguousSectionError(msg)
        heading = heading_block(self._locator.canonical, level=2, toggle=toggle)
        body = build_blocks(body_markdown)
        if toggle:
            heading["heading_2"] = {**_as_dict(heading["heading_2"]), "children": body}
            self._client.append_block_children(page_id, [heading])
        else:
            self._client.append_block_children(page_id, [heading, *body])
        self._verify(page_id, body)
        return SectionWriteResult(
            outcome="created",
            heading=self._locator.canonical,
            blocks_written=len(body) + 1,
            blocks_archived=0,
        )

    def replace(self, page_id: str, section: ResolvedSection, body_markdown: str) -> SectionWriteResult:
        """Rewrite *section*'s body in place, leaving every other block untouched."""
        body = build_blocks(body_markdown)

        def read_owned() -> list[RawAPIDict]:
            current = self._locator.resolve(page_id)
            if current is None or current.heading_id != section.heading_id or current.toggle != section.toggle:
                msg = f"Section {section.heading_text!r} changed since it was resolved."
                raise NotionWriteNotLandedError(msg)
            return self._section_body_blocks(page_id, current)

        writes, archives = self._publish(
            body,
            section.container_id or page_id,
            "" if section.toggle else section.heading_id,
            read_owned,
            section.body_block_ids,
        )
        return SectionWriteResult("replaced", self._locator.canonical, writes, archives)

    def _publish(
        self,
        body: list[RawAPIDict],
        container: str,
        heading: str,
        read: Callable[[], list[RawAPIDict]],
        expected_ids: tuple[str, ...],
    ) -> tuple[int, int]:
        original = read()
        if tuple(str(block["id"]) for block in original) != expected_ids:
            msg = f"Children of {container} changed while reading."
            raise NotionWriteNotLandedError(msg)
        trees = copyable_blocks(self._client.list_block_children, original)
        alignment = align_section_blocks(trees, body)
        retained = set(alignment.positions)
        stale = {block_id: trees[i] for i, block_id in enumerate(expected_ids) if i not in retained}
        for block_id in stale:
            self._check_discussions(block_id)

        ids, writes, archives = self._write_aligned(container, heading, expected_ids, alignment)
        kept = [block for block in read() if str(block["id"]) not in stale]
        if [block["id"] for block in kept] != ids or not self._matches(kept, body):
            msg = f"Container {container} does not contain the requested ordered blocks."
            raise NotionWriteNotLandedError(msg)
        for block_id, snapshot in stale.items():
            owned = next((block for block in read() if block["id"] == block_id), None)
            if owned is None or not self._matches([owned], [snapshot]):
                msg = f"Block {block_id} moved or was edited before archival."
                raise NotionWriteNotLandedError(msg)
            self._check_discussions(block_id)
            self._client.delete_block(block_id)
        if stale:
            final = read()
            if [block["id"] for block in final] != ids or not self._matches(final, body):
                msg = f"Archiving old blocks in {container} did not leave the requested ordered body."
                raise NotionWriteNotLandedError(msg)
        return writes, archives + len(stale)

    def _write_aligned(
        self,
        container: str,
        heading: str,
        expected_ids: tuple[str, ...],
        alignment: BlockAlignment,
    ) -> tuple[list[str], int, int]:
        ids: list[str] = []
        writes = archives = 0
        cursor = 0
        while cursor < len(alignment.desired):
            old = alignment.positions[cursor]
            if old is not None:
                block_id = expected_ids[old]
                if section_block_content(alignment.original[old]) != section_block_content(alignment.desired[cursor]):
                    changed, removed = self._update_tree(block_id, alignment.original[old], alignment.desired[cursor])
                    writes += changed
                    archives += removed
                ids.append(block_id)
                cursor += 1
                continue
            end = cursor + 1
            while end < len(alignment.positions) and alignment.positions[end] is None:
                end += 1
            after = ids[-1] if ids else (heading or None)
            created = self._append(container, alignment.desired[cursor:end], after, expected_ids)
            ids.extend(created)
            writes += len(created)
            cursor = end

        return ids, writes, archives

    def _append(
        self, container: str, body: list[RawAPIDict], after: str | None, original_ids: tuple[str, ...]
    ) -> list[str]:
        receipt = self._client.append_block_children(container, body, after=after)
        created = [str(block["id"]) for block in receipt if block.get("id")]
        if len(created) != len(body) or len(set(created)) != len(created) or set(created).intersection(original_ids):
            msg = f"Container {container} does not contain the expected inserted blocks."
            raise NotionWriteNotLandedError(msg)
        return created

    def _update_tree(self, block_id: str, before: RawAPIDict, wanted: RawAPIDict) -> tuple[int, int]:
        if not self._matches([self._client.get_block(block_id)], [before]):
            msg = f"Block {block_id} was edited before updating."
            raise NotionWriteNotLandedError(msg)
        kind = str(wanted["type"])
        old = dict(_as_dict(before[kind]))
        new = dict(_as_dict(wanted[kind]))
        old_children = old.pop("children", [])
        new_children = new.pop("children", [])
        writes = archives = 0
        if section_block_content(old_children) != section_block_content(new_children):

            def children() -> list[RawAPIDict]:
                return self._client.list_block_children(block_id)

            current = children()
            if not self._matches(current, cast("list[RawAPIDict]", old_children)):
                msg = f"Children of block {block_id} were edited before updating."
                raise NotionWriteNotLandedError(msg)
            writes, archives = self._publish(
                cast("list[RawAPIDict]", new_children), block_id, "", children, tuple(str(b["id"]) for b in current)
            )
        if section_block_content(old) != section_block_content(new):
            self._client.update_block(block_id, {kind: new})
            writes += 1
        return writes, archives

    def _check_discussions(self, block_id: str) -> None:
        discussions = DiscussionEnumerator(self._client).enumerate(block_id)
        discussions.raise_if_incomplete()
        if discussions.comments:
            msg = f"Removing block {block_id} would detach an open discussion."
            raise NotionWriteNotLandedError(msg)

    def _verify(self, page_id: str, body: list[RawAPIDict]) -> None:
        """Check the newly created heading and every ordered block in its body."""
        section = self._locator.resolve(page_id)
        if section is None:
            msg = (
                f"the write reported success but page {page_id} carries no section matching "
                f"{self._locator.canonical!r} on re-fetch — nothing landed."
            )
            raise NotionWriteNotLandedError(msg)
        if not self._matches(self._section_body_blocks(page_id, section), body):
            msg = (
                f"Section {self._locator.canonical!r} on page {page_id} does not contain the requested ordered blocks."
            )
            raise NotionWriteNotLandedError(msg)

    def _matches(self, fetched: list[RawAPIDict], expected: list[RawAPIDict]) -> bool:
        live = copyable_blocks(self._client.list_block_children, fetched)
        return section_block_content(live) == section_block_content(expected)

    def _section_body_blocks(self, page_id: str, section: ResolvedSection) -> list[RawAPIDict]:
        """The live block dicts of *section*'s body, whichever shape it has."""
        if section.toggle:
            return self._client.list_block_children(section.heading_id)
        wanted = set(section.body_block_ids)
        return [block for block in self._client.list_block_children(page_id) if str(block.get("id", "")) in wanted]


def _as_dict(value: object) -> RawAPIDict:
    return cast("RawAPIDict", value) if isinstance(value, dict) else {}

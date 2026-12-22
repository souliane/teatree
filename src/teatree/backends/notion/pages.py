"""Create a child page under a parent the integration already reaches, and verify body writes by re-read.

Notion's API does not let an internal integration create a workspace-level page, so the parent — a
page or a database — is always given, and it must be shared with the integration. The create goes
through the client's write guard like every other mutation, and at most one page per title is
created under a parent: a second run reports ``exists`` having written nothing.
"""

import dataclasses
from typing import cast

from teatree.backends.notion.blocks import build_blocks, literal_rich_text
from teatree.backends.notion.client import APPEND_BATCH_SIZE, NotionClient
from teatree.backends.notion.errors import (
    NotionError,
    NotionNotSharedError,
    NotionPageNotLiveError,
    NotionWriteNotLandedError,
    normalize_object_id,
)
from teatree.backends.notion.liveness import title_of
from teatree.backends.notion.markdown import BlockMarkdownRenderer
from teatree.types import RawAPIDict

WORKSPACE_LEVEL_LIMIT = (
    "Notion's API does not let an internal integration create a workspace-level (top-level private) page, "
    "so a page can only be created under a parent the integration already reaches: "
    "share the parent with the integration named by `t3 notion whoami` (••• → Connections)."
)

#: A probe shorter than this is punctuation or a list marker, not identifying text.
_MIN_PROBE_LENGTH = 3


@dataclasses.dataclass(frozen=True, slots=True)
class CreatedPage:
    outcome: str
    page_id: str
    url: str
    blocks: int


@dataclasses.dataclass(frozen=True, slots=True)
class _Parent:
    link: RawAPIDict
    title_property: str


class PageCreator:
    def __init__(self, client: NotionClient) -> None:
        self._client = client

    def create(self, parent_id: str, *, title: str, blocks: list[RawAPIDict], icon: str, markdown: str) -> CreatedPage:
        parent = self._parent(parent_id)
        existing = self._titled(parent_id, parent, title)
        if existing:
            return self._existing(existing, title=title, blocks=blocks, markdown=markdown)
        created = self._client.create_page(
            parent_id,
            parent=parent.link,
            properties={parent.title_property: {"title": literal_rich_text(title)}},
            children=blocks[:APPEND_BATCH_SIZE],
            icon=icon,
        )
        page_id = str(created.get("id", ""))
        if rest := blocks[APPEND_BATCH_SIZE:]:
            self._client.append_block_children(page_id, rest)
        self._verify_title(page_id, title)
        verify_landed(self._client, page_id, markdown=markdown, expected_blocks=len(blocks))
        return CreatedPage("created", page_id, str(created.get("url", "")), len(blocks))

    def dry_run(self, parent_id: str, *, title: str, blocks: list[RawAPIDict], markdown: str) -> CreatedPage:
        """What :meth:`create` would do — ``exists`` or ``would create`` — having written nothing."""
        parent = self._parent(parent_id)
        existing = self._titled(parent_id, parent, title)
        if existing:
            return self._existing(existing, title=title, blocks=blocks, markdown=markdown)
        self._client.check_writable(parent_id)
        return CreatedPage("would create", "", "", len(blocks))

    def _parent(self, parent_id: str) -> _Parent:
        try:
            block = self._client.get_block(parent_id)
        except NotionNotSharedError as exc:
            msg = f"{exc}\n{WORKSPACE_LEVEL_LIMIT}"
            raise NotionNotSharedError(msg) from exc
        kind = block.get("type")
        if kind == "child_page":
            verdict = self._client.page_liveness(parent_id)
            if not verdict.readable:
                raise verdict.as_error(parent_id)
            return _Parent({"page_id": parent_id}, "title")
        if kind == "child_database":
            if block.get("archived") or block.get("in_trash"):
                msg = f"database {parent_id} is archived or in the trash; create under a live parent instead."
                raise NotionPageNotLiveError(msg)
            return _Parent({"database_id": parent_id}, title_of(self._client.get_database(parent_id))[0] or "title")
        msg = f"{parent_id} is a {kind!r} block; a page can only be created under a page or a database."
        raise NotionError(msg)

    def _titled(self, parent_id: str, parent: _Parent, title: str) -> str:
        if "database_id" in parent.link:
            rows = self._client.query_database(
                parent_id, db_filter={"property": parent.title_property, "title": {"equals": title}}
            )
            return next((str(row.get("id", "")) for row in rows if title_of(row)[1] == title), "")
        return next(
            (
                str(child.get("id", ""))
                for child in self._client.list_block_children(parent_id)
                if child.get("type") == "child_page"
                and cast("RawAPIDict", child.get("child_page") or {}).get("title") == title
            ),
            "",
        )

    def _existing(self, page_id: str, *, title: str, blocks: list[RawAPIDict], markdown: str) -> CreatedPage:
        """A same-title page counts as this create only when it carries the whole body; a shorter one is reported."""
        children = self._client.list_block_children(page_id)
        if missing := _missing_body(self._client, children, markdown, len(blocks)):
            msg = (
                f"page {page_id} under the parent already carries the title {title!r} but {missing}. "
                "If it is an earlier create "
                f"of this page, append the missing blocks with `t3 notion append {page_id} --body-file …`; "
                "otherwise pick another title or delete it and re-run `t3 notion create`. Nothing was written."
            )
            raise NotionWriteNotLandedError(msg)
        return CreatedPage("exists", page_id, str(self._client.get_page(page_id).get("url", "")), 0)

    def _verify_title(self, page_id: str, title: str) -> None:
        landed = title_of(self._client.get_page(page_id))[1]
        if landed != title:
            msg = (
                f"the create reported success but page {page_id} is titled {landed!r}, not {title!r}, on re-fetch — "
                "treat the write as failed."
            )
            raise NotionWriteNotLandedError(msg)


def live_page_markdown(client: NotionClient, reference: str) -> str:
    """The page *reference* names, as Markdown; a page that is not provably the live version is refused."""
    page_id = normalize_object_id(reference)
    if not (verdict := client.page_liveness(page_id)).readable:
        raise verdict.as_error(page_id)
    return BlockMarkdownRenderer(client.list_block_children).render(client.list_block_children(page_id))


def landing_probe(markdown: str) -> str:
    """The text the re-fetch must contain for a Markdown write to count as landed."""
    candidates = [
        line.strip().lstrip("#>-* ") for line in markdown.splitlines() if len(line.strip()) > _MIN_PROBE_LENGTH
    ]
    return candidates[-1] if candidates else ""


def _fields_match(expected: object, found: object) -> bool:
    if isinstance(expected, dict) and isinstance(found, dict):
        return all(_fields_match(value, found.get(key)) for key, value in expected.items())
    if isinstance(expected, list) and isinstance(found, list):
        return len(expected) == len(found) and all(map(_fields_match, expected, found))
    return expected == found


def _blocks_match(client: NotionClient, expected: list[RawAPIDict], found: list[RawAPIDict]) -> bool:
    if len(expected) != len(found):
        return False
    for wanted, actual in zip(expected, found, strict=True):
        kind = str(wanted["type"])
        payload = dict(cast("RawAPIDict", wanted[kind]))
        nested = payload.pop("children", None)
        if actual.get("type") != kind or not _fields_match(payload, actual.get(kind)):
            return False
        if isinstance(nested, list) and not _blocks_match(
            client, nested, client.list_block_children(str(actual["id"]))
        ):
            return False
    return True


def _missing_body(client: NotionClient, children: list[RawAPIDict], markdown: str, expected_blocks: int) -> str:
    if len(children) < expected_blocks:
        return f"gained {len(children)} of {expected_blocks} block(s)"
    if "![" in markdown:
        if not _blocks_match(client, build_blocks(markdown), children[:expected_blocks]):
            return "does not contain the requested image document"
    elif (probe := landing_probe(markdown)) and probe not in BlockMarkdownRenderer(client.list_block_children).render(
        children
    ):
        return f"does not contain {probe!r}"
    return ""


def _verify_body(
    client: NotionClient, page_id: str, children: list[RawAPIDict], markdown: str, expected_blocks: int
) -> None:
    if missing := _missing_body(client, children, markdown, expected_blocks):
        msg = f"the write reported success but page {page_id} {missing} on re-fetch — treat the write as failed."
        raise NotionWriteNotLandedError(msg)


def verify_written_blocks(
    client: NotionClient, page_id: str, *, markdown: str, expected_blocks: int, written_ids: list[str]
) -> None:
    """Check returned block IDs in page order, including inserts between existing sections."""
    ids = set(written_ids)
    selected = [block for block in client.list_block_children(page_id) if block.get("id") in ids]
    if len(ids) != expected_blocks or [block["id"] for block in selected] != written_ids:
        msg = f"page {page_id} did not return the written block IDs in order on re-fetch — treat the write as failed."
        raise NotionWriteNotLandedError(msg)
    _verify_body(client, page_id, selected, markdown, expected_blocks)


def verify_landed(client: NotionClient, page_id: str, *, markdown: str, expected_blocks: int, before: int = 0) -> None:
    """Verify a created page or a write for which only the earlier child count is available."""
    children = client.list_block_children(page_id)
    if "![" in markdown or len(children) - before < expected_blocks:
        children = children[before:]
    _verify_body(client, page_id, children, markdown, expected_blocks)

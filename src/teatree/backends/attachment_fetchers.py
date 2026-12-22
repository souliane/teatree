"""Register the per-source attachment downloaders into core.

The intake attachment manifest (``teatree.core.intake.attachment_manifest``) resolves a
per-kind fetcher from the core registry; the transport lives here in the backends
layer. ``BackendsConfig.ready`` calls :func:`install_attachment_fetchers` so the
downloaders are available to intake and to ``ticket attachments --fetch`` — the same
register-at-ready inversion the reaction publisher uses (core never imports
backends).

A Notion reference is a page or a file, by its exact host (``notion.url_kind``);
any other URL is refused before a request is made. A signed file URL downloads as
it is; a page is read headlessly through the integration-token client and written
as Markdown headed by the identity and credential that read it. The routed
integration token reads first; the served person's own token reads only a page a
ticket references whose issue lives in a project its overlay reads issues from. A
Notion or HTTP failure becomes an :class:`AttachmentFetchError` naming Notion's
own answer, so intake holds on it; a log line, a card and the cached file name a
URL by its address alone, never its query. GitLab-upload and Slack-file refs have no
registered transport and fall to the manual-placement hint.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from teatree.core.intake.attachment_fetch_registry import register_attachment_fetcher
from teatree.core.intake.attachment_manifest import AttachmentFetchError, AttachmentKind
from teatree.core.overlay_repos import reads_issues_of

if TYPE_CHECKING:
    from teatree.backends.notion.client import NotionClient
    from teatree.core.intake.attachment_manifest import AttachmentRef
    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _PageReader:
    client: "NotionClient"
    credential: str


def _page_reader(ticket: "Ticket | None") -> _PageReader:
    from teatree.backends.notion import client, credentials, errors

    try:
        return _PageReader(
            credentials.build_notion_client((ticket.overlay if ticket else "") or None), "the routed integration token"
        )
    except errors.NotionTokenMissingError as missing:
        if ticket is None or not reads_issues_of(ticket):
            raise
        if not (token := client.person_notion_token(client.registered_overlays())):
            msg = f"{missing}\n\nThe served person has no Notion token connected either."
            raise errors.NotionTokenMissingError(msg) from missing
        return _PageReader(client.NotionClient(token=token), "the served person's own token")


def _fetch_notion(ref: "AttachmentRef", dest: Path) -> Path:
    from teatree.backends.notion import attachments, errors, pages, url_kind

    address = url_kind.address_of(ref.source_url)
    try:
        if url_kind.notion_url_kind(ref.source_url) is url_kind.NotionUrlKind.FILE:
            return attachments.download_notion_file(url=ref.source_url, dest=dest)
        reader = _page_reader(ref.referenced_by)
        markdown = pages.live_page_markdown(reader.client, ref.source_url)
        identity = reader.client.describe_identity()
    except errors.NotionError as exc:
        msg = f"{type(exc).__name__}: {str(exc).replace(ref.source_url, address)}"
        raise AttachmentFetchError(msg) from exc
    except httpx.HTTPStatusError as exc:
        msg = f"{type(exc).__name__}: {exc.response.status_code} from {address}"
        raise AttachmentFetchError(msg) from exc
    except httpx.HTTPError as exc:
        msg = f"{type(exc).__name__} from {address}"
        raise AttachmentFetchError(msg) from exc
    logger.info("attachment %s read with %s", address, reader.credential)
    dest.write_text(f"<!-- {address} read by {identity} with {reader.credential} -->\n\n{markdown}", encoding="utf-8")
    return dest


def install_attachment_fetchers() -> None:
    """Register every wired per-source attachment downloader into core."""
    register_attachment_fetcher(AttachmentKind.NOTION, _fetch_notion)

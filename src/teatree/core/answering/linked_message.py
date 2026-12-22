"""The Slack message a link points to, and whether the merge request links in it may be taken as a person wrote them."""

import json
import logging
import re
from dataclasses import dataclass
from itertools import starmap

import httpx

from teatree.core.backend_protocols import MessageReader, MessagingReadRefusedError
from teatree.types import RawAPIDict
from teatree.utils.url_slug import SlackPermalink, pr_ref_from_url

logger = logging.getLogger(__name__)

_LABELLED = re.compile(r"<([^<>|]+)\|([^<>]*)>")
_MR_PATH = re.compile(r"/-/merge_requests/", re.IGNORECASE)
_CUT_MARK = re.compile(r"(?:…|\.\.\.)$")
_MR_LABEL = re.compile(r"(?:(?P<repo>[\w./-]+)\s*)?!(?P<iid>\d+)")
_ANY_URL = re.compile(r"https?://[^\s<>|\"']+", re.IGNORECASE)
#: A linked message carrying any of these was not typed by a person as it reads, so it is only shown back.
_NOT_AS_WRITTEN = ("edited", "bot_id", "subtype", "app_id", "files")


def _normalised(url: str) -> str:
    return url.strip().rstrip("/").casefold()


def _label_names(target: str, label: str) -> bool:
    """Whether *label* shows *target*: its address, its address cut after the request path, or ``[repo ]!iid``."""
    shown, address = _normalised(label), _normalised(target)
    if shown == address:
        return True
    if (cut := _CUT_MARK.sub("", shown)) != shown:
        path_end = address.find("/-/merge_requests/") + len("/-/merge_requests/")
        boundary = cut.endswith("/") or address[len(cut) : len(cut) + 1] in {"", "/"}
        return path_end > len("/-/merge_requests/") and len(cut) >= path_end and address.startswith(cut) and boundary
    if (ref := pr_ref_from_url(target)) is None or (named := _MR_LABEL.fullmatch(label.strip())) is None:
        return False
    repo = [segment for segment in (named["repo"] or "").casefold().split("/") if segment]
    slug = ref.slug.casefold().split("/")
    return int(named["iid"]) == ref.pr_id and (not repo or slug[-len(repo) :] == repo)


def _links_as_shown(message: RawAPIDict, text: str) -> bool:
    """Every merge request link shows its own request, and rich content links exactly the ones the text does."""
    labelled = [(target, label) for target, label in _LABELLED.findall(text) if _MR_PATH.search(target)]
    if not all(starmap(_label_names, labelled)):
        return False
    if not (message.get("blocks") or message.get("attachments")):
        return True
    rich = json.dumps([message.get("blocks") or [], message.get("attachments") or []])
    return _merge_request_links(rich) == _merge_request_links(text)


def _merge_request_links(text: str) -> set[str]:
    return {_normalised(url) for url in _ANY_URL.findall(text) if _MR_PATH.search(url)}


@dataclass(frozen=True, slots=True)
class LinkedMessage:
    author: str = ""
    text: str = ""
    taken_as_written: bool = False


def permalinks_in(text: str) -> list[str]:
    """The Slack message links in *text*, in order."""
    return [url for candidate in _ANY_URL.findall(text) if SlackPermalink.parse(url := candidate.rstrip(".,;:!?)]}"))]


def linked_message(backend: MessageReader, permalink: str, *, require_read: bool = False) -> LinkedMessage:
    """Read the Slack message and its link provenance. Queue consumers use ``require_read`` to retry failures."""
    if (where := SlackPermalink.parse(permalink)) is None:
        return LinkedMessage()
    try:
        message = _read_link(backend, where)
    except MessagingReadRefusedError as refused:
        if require_read and not refused.refused_for_good:
            raise
        logger.warning("The Slack message %s linked in an admin order is not read: %s", permalink, refused.error_code)
        return LinkedMessage()
    except httpx.HTTPError:
        if require_read:
            raise
        logger.exception("The Slack message %s linked in an admin order could not be read", permalink)
        return LinkedMessage()
    if not message:
        return LinkedMessage()
    text = str(message.get("text") or "")
    as_written = not any(message.get(key) for key in _NOT_AS_WRITTEN) and _links_as_shown(message, text)
    author = str(message.get("user") or "")
    return LinkedMessage(author, text, taken_as_written=bool(author) and as_written)


def _read_link(backend: MessageReader, where: SlackPermalink) -> RawAPIDict:
    if not where.thread_ts or where.thread_ts == where.ts:
        return backend.fetch_message(channel=where.channel, ts=where.ts)
    return _reply_at(backend.fetch_thread_replies(channel=where.channel, thread_ts=where.thread_ts), where.ts)


def _reply_at(replies: list[RawAPIDict], ts: str) -> RawAPIDict:
    return next((reply for reply in replies if reply.get("ts") == ts), {})

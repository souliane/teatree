"""Whether a review point may still go on a merge request: it is open, and no thread already carries the point."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from teatree.core.backend_protocols import PrOpenState
from teatree.core.review.forge_actors import ForgeActors, forge_user_type
from teatree.core.review.nit_prefix import label_class, said_words
from teatree.core.review.summary_bullet import listed_bullets
from teatree.utils.forge import note_url
from teatree.visibility import marker

_MARKER = re.compile(r"<!--.*?-->", re.DOTALL)
#: A stamp opens with a lowercase hyphenated name (`ai-review-head: <sha>`, `t3-nit-point:<id>`); prose does not.
_STAMP = re.compile(r"<!--\s*[a-z0-9]+(?:-[a-z0-9]+)+(?=[\s:]|-->)")
#: The hidden marker a published findings review carries; any other stamp makes a note a machine note.
REVIEW_MARKER_PREFIX = f"<!-- {marker('review-verdict')}:"


@dataclass(frozen=True, slots=True)
class PostedThread:
    thread_id: str
    file: str
    line: int
    text: str
    is_open: bool
    ours: bool
    permalink: str
    #: ``"nit"`` for a nit or a historical low-severity label, ``"blocker"`` for a historical blocker, else ``""``.
    label: str = ""
    #: The points a summary review note of ours lists, as ``(label, file, said text)``.
    listed: tuple[tuple[str, str, str], ...] = ()
    markers: tuple[str, ...] = ()
    by_automation: bool = False

    @property
    def says_blocker(self) -> bool:
        """A labelled blocker, or plain words on a file: a review posts its anchored blocker unlabelled."""
        return self.label == "blocker" or (not self.label and bool(self.file))


def state_unread(state: PrOpenState) -> bool:
    """Whether the forge answered neither open, merged nor closed for the merge request."""
    return state not in {PrOpenState.OPEN, PrOpenState.MERGED, PrOpenState.CLOSED}


def closed_refusal(state: PrOpenState, target: str, *, plain_note: bool = False) -> str:
    """Why nothing is posted on *target*: closed, unread, or merged unless the post is a *plain_note*; else ``""``."""
    if state is PrOpenState.OPEN or (plain_note and state is PrOpenState.MERGED):
        return ""
    if state_unread(state):
        return f"the state of {target} could not be read: nothing is posted on it until it reads open"
    return f"{target} is {state.value}, not open: nothing is posted on it"


def machine_written(body: str) -> bool:
    """A note carrying a tool's or an agent's stamp, not our review's marker; a person's hidden remark is none."""
    markers = _MARKER.findall(body)
    return any(_STAMP.match(marker) for marker in markers) and not any(
        marker.startswith(REVIEW_MARKER_PREFIX) for marker in markers
    )


def said_text(body: str) -> str:
    return " ".join(said_words(_MARKER.sub("", body)).split()).casefold()


def is_own_author(username: str, own_authors: Iterable[str]) -> bool:
    login = username.strip().casefold()
    return bool(login) and login in {author.strip().casefold() for author in own_authors}


def posted_threads(
    raw: Iterable[Mapping[str, object]], *, own_authors: frozenset[str], pr_url: str
) -> tuple[PostedThread, ...]:
    actors = ForgeActors.for_url(pr_url)
    return tuple(thread for item in raw if (thread := _read_thread(item, own_authors, pr_url, actors)) is not None)


def thread_carrying(threads: Iterable[PostedThread], *, file: str, text: str, blocking: bool) -> PostedThread | None:
    """Our thread already saying this point, else ``None``: only our own threads suppress a post.

    An open thread saying a blocker (:attr:`PostedThread.says_blocker`) carries one; an open or answered thread with
    no blocker label carries a nit. A review summary can list either.
    """
    said = said_text(text)
    listed = ("blocker" if blocking else "nit", file, said)
    return next(
        (
            thread
            for thread in threads
            if thread.ours
            and (
                listed in thread.listed
                or (
                    thread.file == file
                    and thread.text == said
                    and ((thread.is_open and thread.says_blocker) if blocking else thread.label != "blocker")
                )
            )
        ),
        None,
    )


def point_carried(
    threads: Iterable[PostedThread], *, file: str, text: str, blocking: bool, answered: bool = False
) -> bool:
    """Whether the merge request already shows this point as ours (:func:`thread_carrying`).

    *answered* also counts our blocker thread the author resolved: the point reached them, so the same review does
    not post it again; a new review of the head still does.
    """
    held = tuple(threads)
    if thread_carrying(held, file=file, text=text, blocking=blocking) is not None:
        return True
    said = said_text(text)
    return answered and any(
        thread.ours and thread.file == file and thread.text == said and thread.says_blocker for thread in held
    )


def point_on_the_merge_request(
    threads: Iterable[PostedThread], *, file: str, text: str, blocking: bool, answered: bool = False
) -> bool:
    """Whether the merge request already shows this point, ours (:func:`point_carried`) or a colleague's."""
    held = tuple(threads)
    carried = point_carried(held, file=file, text=text, blocking=blocking, answered=answered)
    return carried or colleague_thread_saying(held, file=file, text=text) is not None


def colleague_thread_saying(threads: Iterable[PostedThread], *, file: str, text: str) -> PostedThread | None:
    """A person's open thread, not ours, already saying this point in the same words on *file* or as a general note."""
    said = said_text(text)
    return next(
        (
            thread
            for thread in threads
            if not thread.ours
            and not thread.by_automation
            and thread.is_open
            and thread.text == said
            and thread.file in {file, ""}
        ),
        None,
    )


def review_marked(threads: Iterable[PostedThread], marker: str) -> bool:
    """Whether a note of ours carries *marker*: that review was posted whole, whatever a send filter did to its text."""
    return bool(marker) and any(thread.ours and marker in thread.markers for thread in threads)


def _listed_points(body: str, *, review_note: bool) -> tuple[tuple[str, str, str], ...]:
    """Each bullet read as :func:`~teatree.core.review.summary_bullet.summary_bullet` wrote it."""
    return tuple(
        (label, file, said_text(text))
        for file, text in listed_bullets(body)
        if (label := label_class(text) or ("blocker" if review_note else ""))
    )


def _read_thread(
    item: Mapping[str, object], own_authors: frozenset[str], pr_url: str, actors: ForgeActors
) -> PostedThread | None:
    notes = item.get("notes")
    first = notes[0] if isinstance(notes, list) and notes else None
    if not isinstance(first, Mapping):
        return None
    raw_position = first.get("position")
    position: Mapping[str, object] = raw_position if isinstance(raw_position, Mapping) else {}
    file = str(position.get("new_path") or position.get("old_path") or first.get("path") or "")
    line = position.get("new_line") or position.get("old_line") or first.get("line") or 0
    author = first.get("author")
    username = str(author.get("username") or "") if isinstance(author, Mapping) else ""
    resolved = item.get("isResolved") is True or item.get("resolved") is True or first.get("resolved") is True
    note_id = first.get("id")
    raw_body = str(first.get("body") or "")
    markers = tuple(_MARKER.findall(raw_body))
    machine_note = machine_written(raw_body)
    body = _MARKER.sub("", raw_body)
    review_note = any(mark.startswith(REVIEW_MARKER_PREFIX) for mark in markers)
    return PostedThread(
        thread_id=str(item.get("id") or ""),
        file=file,
        line=line if isinstance(line, int) else 0,
        text=said_text(body),
        label=label_class(body),
        is_open=not resolved,
        ours=is_own_author(username, own_authors),
        permalink=str(first.get("url") or first.get("web_url") or (note_url(pr_url, note_id) if note_id else pr_url)),
        listed=() if file else _listed_points(body, review_note=review_note),
        markers=markers,
        by_automation=machine_note or actors.is_automation(username, user_type=forge_user_type(first)),
    )

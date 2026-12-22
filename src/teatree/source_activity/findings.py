import logging
from dataclasses import dataclass
from typing import cast

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.review.forge_actors import ForgeActors
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest, notes
from teatree.loop.scanners.pr_findings import is_finding_note, is_open_review_thread
from teatree.ops.models import ForgeWrite
from teatree.source_activity.actors import username
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OpenThread:
    discussion_id: str
    note_id: int
    author: str
    body: str


def open_thread_activity(discussions: list[RawAPIDict], url: str) -> tuple[int, int] | None:
    """The open finding threads and the newest note that keeps one open, or ``None`` for a list it cannot read whole."""
    threads = open_finding_threads(discussions, url)
    if threads is None:
        return None
    return len(threads), max((thread.note_id for thread in threads), default=0)


def open_finding_threads(discussions: list[RawAPIDict], url: str) -> list[OpenThread] | None:
    """The unresolved threads the factory did not write the latest note of, or ``None`` for a list not read whole."""
    ref = pr_ref_from_url(url)
    if ref is None or not _is_complete(discussions):
        return None
    factory_notes = ForgeWrite.objects.landed_note_ids(project_path=ref.slug, merge_request_iid=ref.pr_id)
    return _open_finding_threads(discussions, actors=ForgeActors.for_url(url), factory_notes=factory_notes)


def _is_complete(discussions: list[RawAPIDict]) -> bool:
    return all(
        isinstance(discussion, dict)
        and isinstance(discussion.get("notes"), list)
        and all(isinstance(note, dict) and isinstance(note.get("id"), int) for note in discussion["notes"])
        for discussion in discussions
    )


def _open_finding_threads(
    discussions: list[RawAPIDict], *, actors: ForgeActors, factory_notes: frozenset[int]
) -> list[OpenThread]:
    threads: list[OpenThread] = []
    for discussion in discussions:
        thread = [note for note in notes([discussion]) if not note.get("system")]
        if not is_open_review_thread(thread):
            continue
        last = thread[-1]
        note_id = cast("int", last["id"])
        if note_id not in factory_notes and is_finding_note(last, actors):
            body = "\n\n".join(str(note.get("body") or "") for note in thread)
            threads.append(OpenThread(str(discussion.get("id") or ""), note_id, username(last.get("author")), body))
    return threads


def open_threads_brief(url: str) -> str:
    """The unresolved threads the factory did not speak last in, as the scope of a review follow-up on *url*."""
    ref = pr_ref_from_url(url)
    if ref is None or ref.host_kind != "gitlab":
        return ""
    try:
        threads = open_finding_threads(GitLabMergeRequest.for_url(url).discussions(), url)
    except Exception:
        logger.exception("The open review threads of %s could not be read", url)
        threads = None
    if threads is None:
        return "\nThe unresolved review threads could not be read here: read them on the merge request first."
    if not threads:
        return ""
    listed = "\n".join(
        f"- discussion {thread.discussion_id} (last note by {thread.author or 'unknown'}):\n"
        + fence(f"review thread {thread.discussion_id}", thread.body)
        for thread in threads
    )
    return (
        "\nUnresolved review threads at the current head; fix each one with a commit, "
        "or answer it with your reasons, in its own thread:\n" + listed
    )

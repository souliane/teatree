"""Hand-posted review comments: only a live MR-level note on a merged one, and no point a thread already makes."""

from contextlib import contextmanager
from typing import TYPE_CHECKING

from teatree.backends.gitlab.client import GITLAB_MR_STATE_MAP
from teatree.cli.review.audit import gitlab_mr_url
from teatree.cli.review.todo_gate import InlineAnchor
from teatree.core.backend_protocols import PrOpenState
from teatree.core.intake.forge_payload import author_of
from teatree.core.modelkit.advisory_lock import advisory_session_claim
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.review.fix_reply import FIX_REPLY_FORMAT, has_review_feedback, reply_commit_refs
from teatree.core.review.nit_prefix import is_nit_comment
from teatree.core.review.posted_threads import (
    closed_refusal,
    colleague_thread_saying,
    is_own_author,
    posted_threads,
    thread_carrying,
)
from teatree.core.self_forge_identities import self_identity_set
from teatree.git_sha import is_commit_prefix, is_full_git_sha
from teatree.utils.gitlab_project_path import mr_commits_endpoint

if TYPE_CHECKING:
    from collections.abc import Generator

    from teatree.backends.gitlab.api import GitLabAPI

_DISCUSSION_UNREADABLE = "Refusing the fix reply: could not read discussion state or the replying GitLab identity."


def mr_open_refusal(api: "GitLabAPI", encoded_repo: str, mr: int, *, plain_note: bool = False) -> str:
    row = _read_merge_request(api, encoded_repo, mr)
    state = row.get("state") if isinstance(row, dict) else None
    known = GITLAB_MR_STATE_MAP.get(state, PrOpenState.UNKNOWN) if isinstance(state, str) else PrOpenState.UNKNOWN
    return closed_refusal(known, f"{encoded_repo.replace('%2F', '/')}!{mr}", plain_note=plain_note)


def _read_merge_request(api: "GitLabAPI", encoded_repo: str, mr: int) -> object:
    endpoint = f"projects/{encoded_repo}/merge_requests/{mr}"
    return guarded_read(f"the state of MR !{mr}", lambda: api.get_json(endpoint), neutral=None).value


@contextmanager
def checked_fix_reply(api: "GitLabAPI", encoded_repo: str, mr: int, discussion: str, body: str) -> "Generator[str]":
    refs = reply_commit_refs(body)
    if not refs:
        yield ""
        return
    if "" in refs:
        yield f"Name the pushed commit in the fix reply: '{FIX_REPLY_FORMAT}'"
        return
    with advisory_session_claim(f"gitlab-review-reply:{api.base_url}:{discussion}") as claimed:
        if not claimed:
            yield "Another run is checking the fix reply for this discussion. Read the thread and retry."
            return
        commits = _read_commit_ids(api, encoded_repo, mr)
        if commits is None:
            yield f"Could not verify the pushed commits on !{mr}. Read the merge request and retry the reply."
            return
        if not _refs_match_commits(refs, commits):
            yield f"Name a commit that uniquely matches a pushed commit on !{mr}."
            return
        yield _thread_refusal(api, discussion, commits)


def _read_commit_ids(api: "GitLabAPI", encoded_repo: str, mr: int) -> set[str] | None:
    endpoint = mr_commits_endpoint(f"projects/{encoded_repo}", mr)
    rows = guarded_read(
        f"the commits on MR !{mr}", lambda: api.get_json_paginated(endpoint, require_list=True), neutral=None
    )
    return _full_commit_ids(rows.value)


def _refs_match_commits(refs: tuple[str, ...], commits: set[str]) -> bool:
    return bool(refs) and all(sum(is_commit_prefix(ref, sha) for sha in commits) == 1 for ref in refs)


def _thread_refusal(api: "GitLabAPI", endpoint: str, commits: set[str]) -> str:
    login = guarded_read("the replying GitLab identity", api.current_username, neutral="").value
    discussion = guarded_read(
        "the discussion receiving the fix reply", lambda: api.get_json(endpoint), neutral=None
    ).value
    if not login or not isinstance(discussion, dict):
        return _DISCUSSION_UNREADABLE
    notes = discussion.get("notes")
    if not isinstance(notes, list) or not all(isinstance(note, dict) for note in notes):
        return _DISCUSSION_UNREADABLE
    conversation = [note for note in notes if not note.get("system")]
    if not conversation:
        return _DISCUSSION_UNREADABLE
    resolved = conversation[0].get("resolved")
    if resolved is not False:
        return "This discussion is already resolved." if resolved is True else _DISCUSSION_UNREADABLE
    messages = []
    for note in conversation:
        author, body = author_of(note), note.get("body")
        if not author or not isinstance(body, str):
            return _DISCUSSION_UNREADABLE
        messages.append((author, body))
    reviewer = _discussion_reviewer(messages, login)
    return _review_turn_refusal(messages, reviewer, commits) if reviewer else _DISCUSSION_UNREADABLE


def _discussion_reviewer(messages: list[tuple[str, str]], login: str) -> str:
    opener, _ = messages[0]
    if not is_own_author(opener, (login,)):
        return opener
    return next(
        (
            author
            for author, body in messages
            if not is_own_author(author, (login,)) and has_review_feedback(body) and not reply_commit_refs(body)
        ),
        "",
    )


def _review_turn_refusal(messages: list[tuple[str, str]], reviewer: str, commits: set[str]) -> str:
    seen_feedback: set[str] = set()
    pending = False
    for author, body in messages:
        if is_own_author(author, (reviewer,)):
            if body not in seen_feedback and has_review_feedback(body):
                seen_feedback.add(body)
                pending = True
        elif pending and _refs_match_commits(reply_commit_refs(body), commits):
            pending = False
    if pending:
        return ""
    if not seen_feedback:
        return _DISCUSSION_UNREADABLE
    return "Someone already replied with a verified commit to the latest reviewer message in this discussion."


def _full_commit_ids(rows: object) -> set[str] | None:
    if not isinstance(rows, list):
        return None
    commits = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(sha := row.get("id"), str) or not is_full_git_sha(sha.lower()):
            return None
        commits.add(sha.lower())
    return commits


def check_still_postable(*, api: "GitLabAPI", encoded_repo: str, mr: int, anchor: InlineAnchor, body: str) -> str:
    if refusal := mr_open_refusal(api, encoded_repo, mr):
        return refusal
    file, line = anchor.file, anchor.line
    if not (file and line):
        return ""
    endpoint = f"projects/{encoded_repo}/merge_requests/{mr}/discussions?per_page=100"
    raw = guarded_read(f"the threads of MR !{mr}", lambda: api.get_json_paginated(endpoint), neutral=[]).value
    repo = encoded_repo.replace("%2F", "/")
    login = guarded_read("the posting login", api.current_username, neutral="").value
    base_url = guarded_read("the forge base URL", lambda: str(api.base_url), neutral="").value
    pr_url = gitlab_mr_url(base_url, repo, mr)
    ours = frozenset({*self_identity_set(pr_url), login})
    threads = posted_threads(raw if isinstance(raw, list) else [], own_authors=ours, pr_url=pr_url)
    carried = thread_carrying(threads, file=file, text=body, blocking=not is_nit_comment(body))
    if carried is None and (carried := colleague_thread_saying(threads, file=file, text=body)) is None:
        return ""
    return (
        f"thread {carried.thread_id} already carries this point on {file}:{line}: answer in it with "
        f"`t3 review reply-to-discussion {repo} {mr} {carried.thread_id} <text>`, never a new thread"
    )

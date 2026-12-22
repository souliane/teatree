"""The banned-trailer check over the commits a push adds: a co-author line, an attribution phrase, a closing keyword.

The commits that count are the ones the remote does not hold, so a footer already on the remote, a forge's own merge
commit included, is never answered for. A destination whose namespace matches an overlay's
``close_trailer_banned_namespaces`` also refuses a closing keyword with a reference; every destination refuses the
other two. The list of what is banned is :func:`teatree.hooks.ai_signature_scan.scan_commit_message`.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path

from teatree.config import overlay_code_defaults
from teatree.hooks.ai_signature_scan import scan_commit_message
from teatree.hooks.commit_objects import commit_messages, new_commits
from teatree.utils.close_keywords import namespace_is_banned
from teatree.utils.git_remote import slug_from_remote

_NAMED_COMMITS = 3
REMOVE_THE_LINE = "remove the line from each commit message"


def closing_references_banned(remote_url: str) -> bool:
    patterns = overlay_code_defaults.cold_close_trailer_banned_namespaces()
    slug = slug_from_remote(remote_url)
    return bool(patterns) and (not slug or namespace_is_banned(slug, patterns))


def carried_trailers(texts: Mapping[str, str], *, remote_url: str) -> str:
    """What each message of *texts* (by its label) carries that its destination bans, ``""`` when nothing."""
    closing = closing_references_banned(remote_url)
    named = []
    for label, text in texts.items():
        if findings := scan_commit_message(text, closing_references=closing):
            _, category, line = findings[0]
            named.append(f"{label} carries `{line}` ({category})")
    more = f" and {len(named) - _NAMED_COMMITS} more" if len(named) > _NAMED_COMMITS else ""
    return f"{'; '.join(named[:_NAMED_COMMITS])}{more}"


def without_banned_lines(text: str, *, remote_url: str) -> str:
    """*text* with every line its destination bans removed, and no blank lines left trailing."""
    closing = closing_references_banned(remote_url)
    banned = {lineno for lineno, _, _ in scan_commit_message(text, closing_references=closing)}
    if not banned:
        return text
    kept = [line for lineno, line in enumerate(text.splitlines(), 1) if lineno not in banned]
    return "\n".join(kept).rstrip() + "\n"


def banned_trailer_refusal(
    repo: Path, *, tip: str, held_tips: Sequence[str], remote_url: str, pending_message: str = ""
) -> str:
    """``""`` when no commit *tip* reaches beyond *held_tips*, nor *pending_message*, carries a banned trailer.

    The refusal names each commit and the line to remove; *pending_message* is the message of a commit about to be made.
    """
    commits = new_commits(repo, tip, held_tips)
    messages = None if commits is None else commit_messages(commits, repo)
    if messages is None:
        return "the commits this push adds could not be read; nothing was pushed"
    texts = {f"commit {sha[:10]}": text for sha, text in messages.items()}
    if pending_message:
        texts["the message of the commit this call makes"] = pending_message
    carried = carried_trailers(texts, remote_url=remote_url)
    return f"{carried}: {REMOVE_THE_LINE}; nothing was pushed" if carried else ""

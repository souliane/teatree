"""Predicate enforcing the 4 review-candidate skip-conditions at the CLI/scanner layer.

``t3:reviewer`` is not dispatched when one of these holds:

1. Author is the current user (cannot review own work).
2. Current user already approved the MR (or appears in ``approvers``).
    Sibling condition: any non-system note authored by the current user
    exists (review already engaged).
3. MR state is ``merged`` or ``closed`` (review-channel broadcast points at
    already-done work — ``:white_check_mark:`` the broadcast and skip).
4. The originating Slack broadcast already carries a reaction (any emoji) or a
    thread reply from a HUMAN outside the self-set and the post's author (another
    engineer picked it up). Authoritative Slack member metadata excludes integrations, including
    bot users whose ids share the human-user prefix.

The predicate is shape-tolerant: it reads both GitLab (``author.username``,
``state="opened"``, ``notes``) and GitHub (``user.login``, ``state="open"``)
shapes, plus the heterogeneous ``approvers`` list (strings or
``{"username": ...}`` / ``{"login": ...}`` dicts).
"""

import logging
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from typing import Protocol, cast

from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.forge_payload import author_of
from teatree.core.review.forge_actors import ForgeActors
from teatree.core.self_forge_identities import ForgeLogins, MergeRequestAuthor, OwnPrProof
from teatree.types import RawAPIDict

_MERGED_STATES = ("merged",)
_CLOSED_STATES = ("closed",)

logger = logging.getLogger(__name__)


class AuthorshipVerdict(StrEnum):
    SELF = "self"
    FOREIGN = "foreign"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class AuthorshipAssessment:
    target: str
    author: str
    verdict: AuthorshipVerdict


class AuthorshipObserver(Protocol):
    def __call__(self, assessment: AuthorshipAssessment) -> None: ...


_AUTHORSHIP_OBSERVER: ContextVar[AuthorshipObserver | None] = ContextVar("authorship_observer", default=None)


@contextmanager
def observe_authorship(observer: AuthorshipObserver) -> Generator[None]:
    token = _AUTHORSHIP_OBSERVER.set(observer)
    try:
        yield
    finally:
        _AUTHORSHIP_OBSERVER.reset(token)


def _self_identity_set(current_user: str, self_identities: Iterable[str]) -> set[str]:
    """Union of every identity that counts as the user.

    The user owns more than one identity (a gitlab username plus one or
    more github logins). The self-conditions (author / approver / note)
    must match ANY of them, not only the primary ``current_user`` — an MR
    authored under a secondary alias is still the user's own work and must
    not dispatch ``t3:reviewer``.
    """
    return {name for name in (current_user, *self_identities) if name}


def author_is_self(author: str, *, current_user: str, self_identities: Iterable[str] = ()) -> bool:
    """Whether an author matches a supplied identity, including commit and attestation identities."""
    return bool(author) and author in _self_identity_set(current_user, self_identities)


AUTHORSHIP_UNPROVEN = "owner authorship could not be proved from the forge"


def _is_self_authored(
    mr_url: str,
    host: CodeHostBackend | None,
    identities: Iterable[str],
) -> bool | None:
    """Return proved owner, proved colleague, or unresolved authorship for *mr_url*."""
    return prove_own_pr(mr_url, host, aliases=identities).own


def _read_author(mr_url: str, host: CodeHostBackend | None) -> str:
    """*mr_url*'s author on the forge, ``""`` when it cannot be read."""
    if host is None:
        return ""
    try:
        return host.get_pr_author(pr_url=mr_url) or ""
    except Exception as exc:  # noqa: BLE001 — an unreadable author is the explicit unresolved verdict.
        logger.warning("review authorship: author lookup failed for %s: %s", mr_url, exc)
        return ""


def _observed_authorship(target: str, author: str, verdict: AuthorshipVerdict) -> bool | None:
    observer = _AUTHORSHIP_OBSERVER.get()
    if observer is not None:
        observer(AuthorshipAssessment(target=target, author=author, verdict=verdict))
    if verdict is AuthorshipVerdict.UNREADABLE:
        return None
    return verdict is AuthorshipVerdict.SELF


def is_self_authored(
    mr_url: str,
    host: CodeHostBackend | None,
    identities: Iterable[str],
) -> bool | None:
    """Public boundary for consumers outside the teatree package."""
    return _is_self_authored(mr_url, host, identities)


def prove_own_pr(
    pr_url: str, host: CodeHostBackend | None, *, overlay: str = "", aliases: Iterable[str] = ()
) -> OwnPrProof:
    """Whether *pr_url* is ours, read off the forge and decided by the identity home; our token's own login counts."""
    author = _read_author(pr_url, host)
    proof = OwnPrProof.for_author(
        pr_url, author, login=MergeRequestAuthor.our_login(host, pr_url), overlay=overlay, aliases=aliases
    )
    verdicts = {None: AuthorshipVerdict.UNREADABLE, True: AuthorshipVerdict.SELF, False: AuthorshipVerdict.FOREIGN}
    _observed_authorship(pr_url, author, verdicts[proof.own])
    return proof


def _approver_usernames(mr: RawAPIDict) -> list[str]:
    raw = mr.get("approvers")
    if not isinstance(raw, list):
        return []
    names: list[str] = []
    for entry in raw:
        if isinstance(entry, str):
            names.append(entry)
        elif isinstance(entry, dict):
            entry_dict = cast("RawAPIDict", entry)
            for sub in ("username", "login", "name"):
                value = entry_dict.get(sub)
                if isinstance(value, str) and value:
                    names.append(value)
                    break
    return names


def _self_has_non_system_note(mr: RawAPIDict, identities: set[str]) -> bool:
    notes = mr.get("notes")
    if not isinstance(notes, list):
        return False
    own = {identity.casefold() for identity in identities}
    for note in notes:
        if not isinstance(note, dict):
            continue
        note_dict = cast("RawAPIDict", note)
        if note_dict.get("system") is True:
            continue
        author = note_dict.get("author")
        if isinstance(author, dict):
            author_dict = cast("RawAPIDict", author)
            username = author_dict.get("username") or author_dict.get("login")
            if isinstance(username, str) and username.casefold() in own:
                return True
    return False


def not_claimants(message: RawAPIDict, self_ids: Iterable[str]) -> set[str]:
    """The ids whose reaction or reply takes no review: the owner's, this bot's and the post author's."""
    author = message.get("user")
    return {sid for sid in self_ids if sid} | ({author} if isinstance(author, str) and author else set())


def broadcast_claimed_by_other(
    message: RawAPIDict, *, self_ids: Iterable[str], is_human: Callable[[str], bool] | None = None
) -> bool:
    own = not_claimants(message, self_ids)
    classify = cache(is_human) if is_human is not None else None
    return _reacted_by_other(message, own, classify) or _replied_by_other(message, own, classify)


def _other_person(user: object, own: set[str], classify: Callable[[str], bool] | None) -> bool:
    if not isinstance(user, str) or not user or user in own:
        return False
    if classify is None:
        msg = "Slack review claimant identity is unreadable"
        raise ValueError(msg)
    return classify(user)


def _slack_count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def actor_ids_complete(users: Sequence[object], count: object) -> bool:
    readable = [user for user in users if isinstance(user, str) and user]
    return len(readable) == len(users) and _slack_count(count) == len(set(readable))


def _reacted_by_other(message: RawAPIDict, own: set[str], classify: Callable[[str], bool] | None) -> bool:
    reactions = message.get("reactions")
    if not isinstance(reactions, list):
        return False
    incomplete = False
    for reaction in reactions:
        if not isinstance(reaction, dict):
            continue
        users = cast("RawAPIDict", reaction).get("users")
        if not isinstance(users, list):
            incomplete |= _slack_count(reaction.get("count", 0)) != 0
            continue
        if any(_other_person(user, own, classify) for user in users):
            return True
        incomplete |= not actor_ids_complete(users, reaction.get("count"))
    if incomplete:
        msg = "Slack reaction users are incomplete"
        raise ValueError(msg)
    return False


def _no_reply_evidence(message: RawAPIDict) -> bool:
    return all(_slack_count(message.get(key, 0)) == 0 for key in ("reply_count", "reply_users_count"))


def _replied_by_other(message: RawAPIDict, own: set[str], classify: Callable[[str], bool] | None) -> bool:
    reply_users = message.get("reply_users")
    if isinstance(reply_users, list):
        if any(_other_person(user, own, classify) for user in reply_users):
            return True
        if not reply_users and _no_reply_evidence(message):
            return False
        if reply_users and actor_ids_complete(reply_users, message.get("reply_users_count")):
            return False
    elif _no_reply_evidence(message):
        return False
    msg = "Slack reply users are incomplete"
    raise ValueError(msg)


def should_review_candidate_reasons(
    mr: RawAPIDict,
    *,
    current_user: str,
    self_identities: Iterable[str] = (),
    broadcast: RawAPIDict | None = None,
    is_human: Callable[[str], bool] | None = None,
) -> list[str]:
    """Return the ordered list of skip reasons; empty list means the MR is a candidate.

    ``self_identities`` carries the user's full identity set (gitlab
    username + every github login). The self-conditions match ANY of them
    so an MR authored / approved / commented under a secondary alias is
    recognised as the user's own work. ``current_user`` alone is
    honoured when no aliases are supplied (legacy single-identity callers).
    """
    aliases = tuple(self_identities)
    identities = _self_identity_set(current_user, aliases)
    reasons: list[str] = []
    url = mr.get("web_url") or mr.get("html_url")
    mr_url = url if isinstance(url, str) else ""
    if MergeRequestAuthor.who_wrote(mr_url, author_of(mr), login=ForgeLogins(current_user, aliases)).ours:
        reasons.append("author_is_self")
    approvers = _approver_usernames(mr)
    if identities and identities.intersection(approvers):
        reasons.append("already_approved_by_self")
    actors = ForgeActors.for_url(mr_url)
    if (identities or actors.system_logins) and _self_has_non_system_note(mr, identities | actors.system_logins):
        reasons.append("has_self_note")
    state = mr.get("state")
    if isinstance(state, str):
        if state in _MERGED_STATES:
            reasons.append("state_merged")
        elif state in _CLOSED_STATES:
            reasons.append("state_closed")
    if broadcast is not None and broadcast_claimed_by_other(broadcast, self_ids=identities, is_human=is_human):
        reasons.append("broadcast_reacted_by_other")
    return reasons

"""The one place a deferral is raised: what, why, when or on which registered check, who works it, on which ticket."""

import datetime as dt
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from teatree.core.models import Task, Ticket
from teatree.core.publishing.owner_words import owner_words_verdict, paraphrase_instruction
from teatree.hooks import verbatim_paste
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_filters import WHY_CHARACTERS
from teatree.ops.models.owner_ask_values import Obligation
from teatree.ops.models.owner_ask_vocabulary import CLOSING_STATES, RAISED_BY, AskOrigin, AskState
from teatree.owner_asks.owner_ask_pointer import digest, short_digest
from teatree.owner_asks.words import owner_words
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.credential_scrub import scrub

logger = logging.getLogger(__name__)

DEFAULT_ROLE = "coordinator"
SESSION_REQUESTER = "session"
_ROLE = re.compile(r"[a-z][a-z0-9-]{0,31}")


class ObligationRefusedError(OwnerAskError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"refused: {reason}")


def _normalised(obligation: Obligation) -> Obligation:
    deferred = obligation.due is not None or bool(obligation.condition)
    role = obligation.role.strip() or (DEFAULT_ROLE if deferred else "")
    return replace(obligation, role=role, why=scrub(obligation.why.strip()))


def _as_a_quote(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines())


def _problem(obligation: Obligation) -> str:
    from teatree.owner_asks import conditions

    deferred = obligation.due is not None or bool(obligation.condition)
    unregistered = conditions.refusal(obligation.condition, obligation.condition_args) if obligation.condition else ""
    checks = (
        (
            obligation.origin not in RAISED_BY,
            f"origin {obligation.origin!r} raises no obligation: only a peer, a scanner or a duty does",
        ),
        (
            not (obligation.requester.strip() and obligation.key.strip() and obligation.what.strip()),
            "an obligation needs who raised it, its durable key and what it is",
        ),
        (bool(unregistered), unregistered),
        (
            bool(obligation.condition) and obligation.due is None,
            "a condition is checked on a day: give the due day it is first read",
        ),
        (
            deferred and not obligation.why,
            "a deferral needs its why: what it waits for and what happens if it is forgotten",
        ),
        (
            len(obligation.why) > WHY_CHARACTERS,
            f"the why is at most {WHY_CHARACTERS} characters and this one has {len(obligation.why)}",
        ),
        (
            bool(obligation.role) and not _ROLE.fullmatch(obligation.role),
            f"the role {obligation.role!r} is a lowercase slug such as {DEFAULT_ROLE}",
        ),
    )
    if found := next((message for failed, message in checks if failed), ""):
        return found
    verdict = owner_words_verdict(_as_a_quote(f"{obligation.what}\n{obligation.why}"), owner_words())
    return paraphrase_instruction(verdict) if verdict.outcome == verbatim_paste.REPRODUCED else ""


def raise_obligation(obligation: Obligation) -> OwnerAsk:
    """File an obligation once per key: a peer, scanner or duty owes it, never the owner."""
    normalised = _normalised(obligation)
    if problem := _problem(normalised):
        raise ObligationRefusedError(problem)
    return OwnerAsk.objects.create_obligation(normalised)


_FOLLOWS = ":after:"


def raise_open_obligation(obligation: Obligation, *, follows: tuple[AskState, ...] = CLOSING_STATES) -> OwnerAsk:
    """The row standing for *obligation*: one that closed in a *follows* state is followed by a fresh one."""
    key = obligation.key
    while (ask := raise_obligation(replace(obligation, key=key))).state in follows:
        key = f"{obligation.key}{_FOLLOWS}{ask.pk}"
    return ask


def followed_key(key: str) -> str:
    """The obligation key a row filed by :func:`raise_open_obligation` stands for, without its follower suffix."""
    head, follows, closed = key.rpartition(_FOLLOWS)
    return head if follows and closed.isdigit() else key


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionDeferral:
    """A deferral as a session writes it: the words, the day, and the registered check with its arguments."""

    what: str
    why: str = ""
    due: str = ""
    condition: str = ""
    condition_args: Mapping[str, object] = field(default_factory=dict)
    role: str = ""
    ticket: int | None = None


def _due_day(raw: str) -> dt.date | None:
    if not raw.strip():
        return None
    try:
        return dt.date.fromisoformat(raw.strip())
    except ValueError as exc:
        msg = f"{raw!r} is not a YYYY-MM-DD due day"
        raise ObligationRefusedError(msg) from exc


def _host_ticket(pk: int | None) -> Ticket | None:
    if pk is None:
        return None
    if (ticket := Ticket.objects.filter(pk=pk).first()) is None:
        msg = f"no ticket {pk}"
        raise ObligationRefusedError(msg)
    return ticket


def raise_session_deferral(request: SessionDeferral) -> OwnerAsk:
    """The one raise a session's `asks raise` and the MCP tool share: a peer's deferral, keyed by its own words."""
    if not (request.due.strip() or request.condition.strip()):
        msg = "a deferral needs a due day or a condition"
        raise ObligationRefusedError(msg)
    host = _host_ticket(request.ticket)
    scope = f"{SESSION_REQUESTER}:ticket-{host.pk}" if host else SESSION_REQUESTER
    return raise_open_obligation(
        Obligation(
            origin=AskOrigin.PEER,
            requester=SESSION_REQUESTER,
            key=f"{AskOrigin.PEER}:{FACTORY_OVERLAY}:{scope}:{short_digest(digest(request.what))}",
            what=request.what,
            why=request.why,
            due=_due_day(request.due),
            condition=request.condition.strip(),
            condition_args=request.condition_args,
            role=request.role,
            ticket=host,
        )
    )


def raise_open_item(task: Task, what: str) -> str:
    """File an open item of a run's result as an obligation of that run's ticket; the row it is named by, or none."""
    try:
        ask = raise_obligation(
            Obligation(
                origin=AskOrigin.PEER,
                requester=f"task:{task.pk}",
                key=f"{AskOrigin.PEER}:{FACTORY_OVERLAY}:open-item:{task.pk}:{short_digest(digest(what))}",
                what=what,
                ticket=task.ticket,
            )
        )
    except ObligationRefusedError as exc:
        logger.warning("task %s: an open item is left unfiled: %s", task.pk, exc)
        return ""
    return f"ask:{ask.pk}"


def is_open_obligation(pk: int) -> bool:
    """Whether *pk* names an obligation a peer, scanner or duty raised that the ledger still holds open."""
    return OwnerAsk.objects.open().exclude(origin=AskOrigin.OWNER).filter(pk=pk).exists()

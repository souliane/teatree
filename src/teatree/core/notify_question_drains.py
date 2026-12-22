"""Tick-level DeferredQuestion → Slack drains over :func:`notify_user`.

The cross-tick re-delivery drains for the durable question backlog, split out
of ``teatree.core.notify`` (at its module-health LOC cap). Both post pending
:class:`DeferredQuestion` rows to the user's DM through the canonical
:func:`teatree.core.notify.notify_user` egress:

* :func:`drain_deferred_questions` — the away→present resurface of the whole
    pending backlog (manual ``questions resurface`` + the auto away→present
    transition);
* :func:`drain_unmirrored_deferred_questions` — the headless ask-loop poster:
    posts rows with no Slack mirror yet under their subject ticket when known,
    otherwise at the DM root, and stamps the card's own mirror coordinates;
* :func:`reask_escalated_questions` — the recurring per-question bump, posted
    in its subject ticket thread when known, otherwise its mirror thread,
    once per escalation generation.
    It records no row and re-records nothing: ``DeferredQuestion.record`` returns
    the existing pending row for a marker, so a re-ask built on it posts nothing
    at all.

The INFO-redelivery peer (``drain_undelivered_notifies``) stays in
``teatree.core.notify`` — a different durability concern (no-backend at post
time vs. no-mirror / away at ask time).
"""

import datetime as dt
import logging
import os
import threading
import time
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import reduce
from operator import or_
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core import notify_targets
from teatree.core.factory import access_failure
from teatree.core.factory.report import ReportKind, report
from teatree.core.loop_lease_liveness import namespace_is_proven
from teatree.core.modelkit.card_composition import postable
from teatree.core.modelkit.owner_decision import owner_decision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.reask_cadence import (
    OWNER_QUIET_UNTIL,
    REASK_KEY_PREFIX,
    bump_due,
    first_posted_at,
    owner_quiet_at,
    reask_key,
)
from teatree.core.models import BotPing, DeferredQuestion, LoopLease, ThreadBinding, TicketDmPost, TicketDmThread
from teatree.core.models.question_subject import blocks_a_merge
from teatree.core.notify import resolve_owner_dm_backend
from teatree.core.notify_types import NotifyOptions, NotifyOutcome, NotifyReason
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.owner_dm import admin_card_limits, card_topics
from teatree.core.owner_dm.card_send import send_owner_question
from teatree.core.owner_dm.owner_presence import owner_at_slack
from teatree.core.owner_dm.question_exhibit import EXHIBIT_TEXT, missing_exhibits
from teatree.core.owner_dm.question_ticket import single_question_ticket_id
from teatree.core.owner_dm.ticket_dm_delivery import root_is_deleted
from teatree.core.owner_question_message import (
    bump_text,
    owner_question_text,
    render_blocks,
    render_text,
    replace_root,
    shown_problems_for,
    withheld_message,
)
from teatree.core.publishing.slack_blocks import block_texts
from teatree.core.question_heal import CardWording, live_owner_questions, withdraw_healed, withhold
from teatree.core.review.outbound_wording import secret_refusal
from teatree.core.send_proxy import SendRequest
from teatree.loop.preset_resolution import owner_zone
from teatree.types import question_card_kind
from teatree.utils.overlay_pin import overlay_pinned

#: Prefix of the ``BotPing`` idempotency key :func:`drain_deferred_questions` writes.
#: The selection reads this ledger back so a settled head never hides a pending row.
_RESURFACE_KEY_PREFIX = "resurface-deferred-question:"


def _resurface_candidates(rows: Iterable[DeferredQuestion]) -> list[DeferredQuestion]:
    statuses = {
        key.removeprefix(_RESURFACE_KEY_PREFIX): status
        for key, status in (
            BotPing.objects.filter(idempotency_key__startswith=_RESURFACE_KEY_PREFIX)
            .exclude(BotPing.redeliverable_q())
            .values_list("idempotency_key", "status")
        )
    }
    # Re-render refusals to detect corrections, after pending work gets the send budget.
    eligible = (row for row in rows if statuses.get(row.stable_notify_ref) in {None, BotPing.Status.REFUSED})
    return sorted(eligible, key=lambda row: row.stable_notify_ref in statuses)


if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)

_MIRROR_KEY_PREFIX = "mirror-deferred-question:"
NIGHT_HOLD = f"held until {OWNER_QUIET_UNTIL:%H:%M} (quiet hours)"
#: Why an admin card is not posted while no admin channel is set: it never goes to one admin's private chat.
ADMIN_CHANNEL_HOLD = "waits for the admin card channel setting"
_STRANDED_SEND_WINDOW = dt.timedelta(hours=1)

_QUESTION_PING_KEY_PREFIXES = (_RESURFACE_KEY_PREFIX, _MIRROR_KEY_PREFIX, REASK_KEY_PREFIX)

#: One sender across every process: a live holder keeps it for its whole send, a dead one frees it.
_QUESTION_PING_SLOT = "work:owner-question-ping"
_QUESTION_PING_SESSION_PREFIX = "question-ping:"
#: ``starttime`` is field 22 of ``/proc/<pid>/stat``; the fields after the ``)``-closed comm start at field 3.
_PROCFS_STARTTIME_INDEX = 19
#: How long a sender whose liveness this venue cannot verify keeps the slot.
_QUESTION_PING_SLOT_TTL_SECONDS = 120
#: Threads of one process share its pid, which the slot's liveness check cannot tell apart.
_QUESTION_PING_THREAD_GUARD = threading.Lock()
#: The measured 11.04s send fits this wait inside the shared 60s scan deadline.
_QUESTION_PING_THREAD_WAIT_SECONDS = 15
_QUESTION_DRAIN_BUDGET_SECONDS = 45
_QUESTION_SEND_RESERVE_SECONDS = 12


def _deadline_for_pass(deadline: float | None) -> float:
    return deadline if deadline is not None else time.monotonic() + _QUESTION_DRAIN_BUDGET_SECONDS


def _send_time_available(deadline: float) -> bool:
    return time.monotonic() + _QUESTION_SEND_RESERVE_SECONDS <= deadline


def _question_ping_keys() -> Q:
    return reduce(or_, (Q(idempotency_key__startswith=prefix) for prefix in _QUESTION_PING_KEY_PREFIXES))


def owner_quiet_now() -> bool:
    """Whether it is in the quiet hours of the owner's zone, when re-asks are held."""
    return owner_quiet_at(timezone.now().astimezone(owner_zone()).time())


def night_hold_now() -> bool:
    """Whether a first card waits for the quiet hours to end: the owner has not been at Slack for a while either."""
    return owner_quiet_now() and not owner_at_slack()


def sending_hold(row: DeferredQuestion, *, first_post: bool, user_id: str = "") -> str:
    """Why *row* is not sent now, empty when it is: quiet hours hold a private chat only, never the admin channel."""
    addressee = notify_targets.question_addressee(row, owner_id=user_id or notify_targets.resolve_user_id())
    if addressee.channel:
        return ""
    if addressee.waits_for_channel:
        return ADMIN_CHANNEL_HOLD
    if first_post:
        return NIGHT_HOLD if night_hold_now() and not blocks_a_merge(row) else ""
    return NIGHT_HOLD if owner_quiet_now() else ""


def _not_held(rows: Iterable[DeferredQuestion], *, first_post: bool, user_id: str) -> list[DeferredQuestion]:
    """*rows* without those :func:`sending_hold` holds; the held ones are named in one log line per reason."""
    kept: list[DeferredQuestion] = []
    held: dict[str, list[int]] = {}
    for row in rows:
        if hold := sending_hold(row, first_post=first_post, user_id=user_id):
            held.setdefault(hold, []).append(row.pk)
        else:
            kept.append(row)
    for hold, pks in held.items():
        logger.info("Admin questions %s are not sent: %s", pks, hold)
    return kept


@contextmanager
def question_ping_slot(*, deadline: float | None = None, wait_for_sender: bool = True) -> Generator[bool]:
    end = _deadline_for_pass(deadline)
    if not _send_time_available(end):
        yield False
        return
    wait = min(_QUESTION_PING_THREAD_WAIT_SECONDS, max(0.0, end - time.monotonic() - _QUESTION_SEND_RESERVE_SECONDS))
    if not _QUESTION_PING_THREAD_GUARD.acquire(timeout=wait if wait_for_sender else 0):
        logger.info(
            "Another drain in this process still holds the owner question-ping slot after %ss; "
            "this ping waits for the next pass",
            wait,
        )
        yield False
        return
    try:
        with _held_question_ping_slot() as held:
            yield held and _send_time_available(end)
    finally:
        _QUESTION_PING_THREAD_GUARD.release()


_question_ping_slot = question_ping_slot


def _process_start_token(pid: int) -> str:
    """When *pid* started, from procfs, so a pid reused by a later process reads differently; ``""`` if unreadable."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return ""
    fields = stat.rpartition(")")[2].split()
    return fields[_PROCFS_STARTTIME_INDEX] if len(fields) > _PROCFS_STARTTIME_INDEX else ""


def _pid_names_a_later_process(session: str) -> bool:
    pid_text, _, rest = session.removeprefix(_QUESTION_PING_SESSION_PREFIX).partition(":")
    recorded_start = rest.partition(":")[0]
    current_start = _process_start_token(int(pid_text)) if pid_text.isdigit() and recorded_start else ""
    return bool(current_start) and current_start != recorded_start


def _release_a_stranded_holder() -> None:
    """Free the slot from a sender that cannot still be sending, whether its pid was reused or cannot be verified."""
    holder = (
        LoopLease.objects.filter(name=_QUESTION_PING_SLOT)
        .values("session_id", "owner_pid_namespace", "acquired_at", "lease_expires_at")
        .first()
    )
    if holder is None or not holder["session_id"].startswith(_QUESTION_PING_SESSION_PREFIX):
        return
    session = holder["session_id"]
    # Another container's pid names an unrelated process there, so only a proven namespace may act on the pid.
    if namespace_is_proven(holder["owner_pid_namespace"]):
        if _pid_names_a_later_process(session):
            LoopLease.objects.release_ownership(_QUESTION_PING_SLOT, session_id=session)
        return
    now = timezone.now()
    if holder["lease_expires_at"] is None or holder["lease_expires_at"] >= now:
        return
    with transaction.atomic():
        # A live send can outlast its claim and must keep the serialized slot.
        if BotPing.objects.filter(
            _question_ping_keys(), status=BotPing.Status.SENDING, posted_at__gt=now - _STRANDED_SEND_WINDOW
        ).exists():
            return
        LoopLease.objects.filter(
            name=_QUESTION_PING_SLOT, session_id=session, acquired_at=holder["acquired_at"]
        ).update(session_id="", owner_pid=None, owner_pid_namespace="", acquired_at=None, lease_expires_at=None)


@contextmanager
def _held_question_ping_slot() -> Generator[bool]:
    pid = os.getpid()
    session = f"{_QUESTION_PING_SESSION_PREFIX}{pid}:{_process_start_token(pid)}:{threading.get_ident()}"
    _release_a_stranded_holder()
    won, _holder = LoopLease.objects.claim_ownership(
        _QUESTION_PING_SLOT, session_id=session, owner_pid=pid, ttl_seconds=_QUESTION_PING_SLOT_TTL_SECONDS
    )
    if not won:
        logger.info("Another live sender holds the owner question-ping slot; this ping waits for the next pass")
        yield False
        return
    try:
        yield True
    finally:
        LoopLease.objects.release_ownership(_QUESTION_PING_SLOT, session_id=session)


def _checked(
    rows: Iterable[DeferredQuestion], *, backend: "MessagingBackend | None", user_id: str
) -> list[DeferredQuestion]:
    """The rows that may be sent. One that may not be asked is withheld, never posted, bumped or counted.

    One that only breaks the wording rules is worded again first; what its rewrites could not mend goes out as written.
    """
    sendable: list[DeferredQuestion] = []
    for row in rows:
        check = CardCheck(row, user_id or notify_targets.resolve_user_id())
        if not (kept := check.kept_back()):
            if not CardWording(row, check.wording_breaches()).waits_for_a_rewrite():
                sendable.append(row)
        elif withhold(row, [*check.wording_breaches(), *kept]):
            if question_card_kind(row) is None:
                report(ReportKind.CARD_KIND_REFUSED, subject=str(row.pk))
            if secret := check.secret():
                withheld = f"owner card {row.pk} was withheld instead of sent, because {secret}"
                report(ReportKind.CARD_TEXT_REFUSED, subject=str(row.pk), summary=withheld)
            if row.slack_ts:
                _replace_root(row, backend)
    return sendable


@dataclass(frozen=True, slots=True)
class CardCheck:
    """What the send of a card finds against it: why it may not be asked at all, and which wording rules it breaks."""

    row: DeferredQuestion
    owner_id: str = ""

    def _card(self) -> QuestionCard | None:
        return QuestionCard.from_row(self.row.evidence, self.row.options_json) if self._evidence() else None

    def _evidence(self) -> Mapping[str, object]:
        return self.row.evidence if isinstance(self.row.evidence, dict) else {}

    def secret(self) -> str:
        return CardWording.secret_in(self.row) or secret_refusal(render_text(self.row))

    def kept_back(self) -> list[str]:
        """Why the card may not be asked, however it is worded; empty for one a person can answer."""
        card = self._card()
        problems = card.view(self.row.question).content_problems() if card is not None else ["owner card is missing"]
        problems += filter(None, [self.secret()])
        for overlay in get_all_overlays().values():
            problems.extend(overlay.owner_question_problems(self.row))
        if question_card_kind(self.row) is None:
            decision = owner_decision(self._evidence().get("decision"))
            problems.append(f"{decision or 'no decision'} cannot be raised to the owner")
        return problems

    def wording_breaches(self) -> list[str]:
        """Every wording rule the card breaks as it would be sent: its own, the message's and its readers'."""
        card = self._card()
        said = card.wording_problems(owner_question_text(self.row)) if card is not None else []
        found = [*shown_problems_for(self.row), *said, *send_refusals(self.row, owner_id=self.owner_id)]
        content = {*(card.view(self.row.question).content_problems() if card is not None else []), self.secret()}
        return [problem for problem in dict.fromkeys(found) if problem not in content]


def send_refusals(row: DeferredQuestion, *, owner_id: str = "") -> list[str]:
    """The text rules the send would refuse *row* for, so it is worded again instead of refused on every pass."""
    from teatree.core.owner_dm.admin_post_contract import text_problems

    text, blocks = render_text(row), render_blocks(row)
    addressee = notify_targets.question_addressee(row, owner_id=owner_id or notify_targets.resolve_user_id())
    held = SendRequest.notice(text, blocks, addressee).wording_reason()
    problems = [*(str(problem) for shown in (text, *block_texts(blocks)) for problem in text_problems(shown)), held]
    return [problem for problem in dict.fromkeys(problems) if problem]


def _replace_root(row: DeferredQuestion, backend: "MessagingBackend | None") -> None:
    target = backend or resolve_owner_dm_backend()[0]
    if target is None:
        return
    replace_root(row, withheld_message(), target)


def _post(
    row: DeferredQuestion, key: str, *, backend: "MessagingBackend | None", user_id: str, now: dt.datetime
) -> NotifyOutcome:
    """Send a card or chase; route a known subject to its ticket or its topic thread and add the owner mention."""
    row.refresh_from_db()
    if not row.is_pending or not postable(row.composed_at, row.evidence) or row.audience != row.Audience.ADMIN_QUESTION:
        return NotifyOutcome(sent=False, error="the owner card changed before delivery")
    mirrored = bool(row.slack_ts)
    ticket_id = single_question_ticket_id(row)
    thread = row.thread_ts if mirrored else card_topics.thread_root(row, owner_id=user_id)
    old_root = (
        TicketDmThread.objects.filter(ticket_id=ticket_id, channel=row.slack_channel, root_ts=row.slack_ts).exists()
        if mirrored and ticket_id is not None
        else False
    )
    target = (backend or resolve_owner_dm_backend()[0]) if old_root else None
    deleted_root = bool(old_root and target and root_is_deleted(target, row.slack_channel, row.slack_ts))
    outcome = send_owner_question(
        bump_text(row, now=now) if mirrored and not deleted_root else render_text(row),
        key,
        NotifyOptions(
            backend=backend,
            user_id=user_id or None,
            thread_ts=thread or ("" if ticket_id is not None else row.slack_ts),
            fallback_thread_ts="" if deleted_root else row.slack_ts,
            ticket_id=ticket_id,
            question_id=row.pk,
            linkify=False,
            blocks=None if mirrored and not deleted_root else render_blocks(row),
        ),
    )
    if deleted_root and outcome.sent:
        ping = BotPing.objects.filter(idempotency_key=key, status=BotPing.Status.SENT).first()
        if (
            ping
            and ping.posted_ts
            and TicketDmPost.objects.filter(channel=ping.channel_ref, slack_ts=ping.posted_ts, question=row).exists()
        ):
            changed = DeferredQuestion.objects.filter(
                pk=row.pk, slack_ts=row.slack_ts, answered_at__isnull=True, dismissed_at__isnull=True
            ).update(slack_ts=ping.posted_ts, slack_channel=ping.channel_ref)
            if changed:
                row.slack_ts = ping.posted_ts
                row.slack_channel = ping.channel_ref
    return outcome


def _stamp_mirror_from(row: DeferredQuestion, key: str) -> bool:
    """Read the delivered ``BotPing`` coordinates back onto *row*; ``True`` on the stamp.

    Verify-by-re-read: only a ``SENT`` ping with a real ``posted_ts`` may become a
    binding identity, and :meth:`DeferredQuestion.mark_mirrored` is a single-use CAS
    so a concurrent drain cannot re-stamp.
    """
    ping = BotPing.objects.filter(idempotency_key=key, status=BotPing.Status.SENT).first()
    stamped = bool(ping and ping.posted_ts and row.mark_mirrored(channel=ping.channel_ref, slack_ts=ping.posted_ts))
    if stamped:
        card_topics.record_opened_thread(row)
    nested = TicketDmPost.objects.filter(channel=row.slack_channel, slack_ts=row.slack_ts, question=row).exists()
    if stamped and not nested and (parked_task := row.parked_task) is not None:
        try:
            ThreadBinding.bind(
                ticket=parked_task.ticket, channel=row.slack_channel, thread_ts=card_topics.card_thread(row)
            )
        except ValueError:
            logger.exception("Question mirror thread binding conflicts with a different ticket")
    return stamped


def _still_waiting(row: DeferredQuestion) -> bool:
    """Whether *row* is still open right before the post; an admin may have answered since the walk began."""
    return DeferredQuestion.owner_pending().filter(pk=row.pk).exists() and row.pk not in card_topics.answered_in_thread(
        [row]
    )


def reask_escalated_questions(
    *,
    user_id: str = "",
    overlay: str = "",
    backend: "MessagingBackend | None" = None,
    now: dt.datetime | None = None,
    deadline: float | None = None,
) -> tuple[int, int]:
    """Bump the oldest escalated questions IN THEIR OWN THREADS; return ``(bumped, candidates)``.

    The per-question half of the recurring nag, and the half whose answers can
    actually land. It writes NO row and touches no ``slack_ts``: re-asking by
    re-recording is a no-op, because :meth:`DeferredQuestion.record` returns the
    EXISTING pending row for a dedupe marker — a pending row IS the mute — and
    dismissing-and-recreating would break that mute and cut the single-use audit
    chain. So the bump rides the row and its ticket or mirror thread, and the
    only new state is one ``BotPing`` under ``reask:<stable_notify_ref>:<gap>``, where
    ``gap`` is the widening bump index :func:`~teatree.core.modelkit.reask_cadence.bump_due`
    derives from the row's age, so every tick between two bumps collapses onto the delivered ping.

    The count is of NEW bumps: a key the ledger has already delivered returns a sent
    outcome too, so counting that would report a fresh nag on every tick between bumps.

    Escalated rows come first and, within each half, the oldest — the rows the age
    backstop has already stamped as sat-past-the-ceiling. Only MIRRORED rows are
    candidates: an un-mirrored row has no thread to bump into, and it belongs to
    :func:`drain_unmirrored_deferred_questions`, which posts its first copy and
    stamps the card timestamp this function then reuses.

    A row already bumped at its current gap, or whose thread the owner has written in since it was
    posted, is dropped before the send walk.
    """
    end = _deadline_for_pass(deadline)
    checked = _checked(live_owner_questions(), backend=backend, user_id=user_id)
    rows = [row for row in checked if row.slack_ts and postable(row.composed_at, row.evidence)]
    if not rows:
        return 0, 0

    stamped_at = now or timezone.now()
    answered = card_topics.answered_in_thread(rows)
    due = [
        (row, gap)
        for row in rows
        if row.pk not in answered and (gap := bump_due(first_posted_at(row.slack_ts, row.created_at), now=stamped_at))
    ]
    delivered = BotPing.delivered_keys(reask_key(row.stable_notify_ref, gap) for row, gap in due)
    awake = {row.pk for row in _not_held((row for row, _gap in due), first_post=False, user_id=user_id)}
    urgent = sorted(
        ((row, gap) for row, gap in due if row.pk in awake and reask_key(row.stable_notify_ref, gap) not in delivered),
        key=lambda pair: (pair[0].escalated_at is None, pair[0].created_at),
    )

    bumped = 0
    with overlay_pinned(overlay):
        for row, gap in urgent:
            with _question_ping_slot(deadline=end) as open_slot:
                if not open_slot:
                    break
                if not _still_waiting(row):
                    continue
                outcome = _post(
                    row, reask_key(row.stable_notify_ref, gap), backend=backend, user_id=user_id, now=stamped_at
                )
            # NEW bumps only. ``sent`` is also true for a key the ledger already
            # delivered, so counting it would report a fresh nag on every tick inside
            # the bucket — the count is what says whether the owner was disturbed.
            if outcome.sent and outcome.reason is not NotifyReason.ALREADY_SENT:
                bumped += 1
    return bumped, len(rows)


def drain_deferred_questions(
    *, user_id: str = "", overlay: str = "", backend: "MessagingBackend | None" = None, deadline: float | None = None
) -> tuple[int, int]:
    """Re-post pending questions, adding the owner mention at send time.

    The single canonical away→present drain. Both the manual
    ``t3 teatree questions resurface`` command and the automatic
    ``write_override(MODE_PRESENT)`` away→present transition call this — one code
    path, no duplicated egress logic.

    A uniquely identified subject routes to its ticket thread. Other cards use
    the existing mirror thread or post at the DM root, and every card retains
    its own message timestamp for reply and button binding.

    Idempotent per question (the ``BotPing`` ledger dedupes the per-question
    ``resurface-deferred-question:<stable-ref>`` key — the row's
    :attr:`~teatree.core.models.deferred_question.DeferredQuestion.stable_notify_ref`,
    never its local pk), so re-running on a later tick or after a manual
    ``resurface`` never double-posts. The ledger is read before the walk so
    settled rows cannot hide pending ones. Each pass stops before its deadline.
    Fails open: a delivery
    failure for one question is recorded on its ``BotPing`` row by
    :func:`notify_user` and never aborts the drain or raises. Returns
    ``(delivered, total)``.
    """
    # DM only owner-audience rows; INTERNAL escalations (repair-loop / dispatch
    # health the box raised about itself) stay logged/statusline-only.
    end = _deadline_for_pass(deadline)
    checked = _checked(live_owner_questions(), backend=backend, user_id=user_id)
    owner_rows = [row for row in checked if postable(row.composed_at, row.evidence)]
    pending_total = len(owner_rows)
    rows = _not_held(_resurface_candidates(owner_rows), first_post=False, user_id=user_id)
    if not rows:
        # Nothing NEW to send. The backlog total is still reported so a caller cannot
        # read "0 delivered" as "queue empty".
        return 0, pending_total

    delivered = 0
    with overlay_pinned(overlay):
        for row in rows:
            key = f"{_RESURFACE_KEY_PREFIX}{row.stable_notify_ref}"
            # A resurfaced question the owner cannot answer spends attention for nothing.
            with _question_ping_slot(deadline=end) as open_slot:
                if not open_slot:
                    break
                sent = _post(row, key, backend=backend, user_id=user_id, now=timezone.now()).sent
            if not sent:
                continue
            delivered += 1
            if not row.slack_ts:
                _stamp_mirror_from(row, key)

    return delivered, pending_total


def drain_unmirrored_deferred_questions(
    *, user_id: str = "", overlay: str = "", backend: "MessagingBackend | None" = None, deadline: float | None = None
) -> tuple[int, int]:
    """Post unmirrored questions, adding the owner mention at send time, and stamp the mirror.

    The tick-level outbound poster for the headless ask-loop (peer of
    ``drain_undelivered_notifies``): the SDK lane, and any repair-halt row
    recorded before halts became health signals, hold a pending question with no
    ``slack_ts`` and nobody posts it. This drain posts each via
    :func:`notify_user` (idempotent under the
    ``mirror-deferred-question:<stable-ref>`` key — the row's
    :attr:`~teatree.core.models.deferred_question.DeferredQuestion.stable_notify_ref`,
    never its local pk) and, on a confirmed send, reads the delivered ``BotPing`` coordinates
    back and stamps ``slack_ts``/``slack_channel`` so the reply scanner can later
    bind a reply (verify-by-re-read). A row that does not deliver (no backend
    resolved in this context) is left un-mirrored — the durable row IS the
    fallback — and retried next tick. Returns ``(mirrored, total)``.

    In the quiet hours of the owner's zone only a card whose ticket has a live pull
    request is posted, unless the owner is at Slack; the rest stay pending and go out in the first pass after them.
    The pass stops before its deadline; pending rows remain for the next pass.
    """
    end = _deadline_for_pass(deadline)
    CardWording.bring_back(lambda row: bool(CardCheck(row).kept_back()))
    composed = withdraw_healed(DeferredQuestion.unmirrored_pending().composed())
    sendable = [row for row in composed if postable(row.composed_at, row.evidence)]
    rows = _checked(sendable, backend=backend, user_id=user_id)
    rows = _not_held(rows, first_post=True, user_id=user_id)
    mirrored = 0
    with overlay_pinned(overlay):
        for row in rows:
            key = f"{_MIRROR_KEY_PREFIX}{row.stable_notify_ref}"
            with _question_ping_slot(deadline=end) as open_slot:
                if not open_slot:
                    break
                sent = _post(row, key, backend=backend, user_id=user_id, now=timezone.now()).sent
            if not sent:
                continue
            if _stamp_mirror_from(row, key):
                mirrored += 1

    admin_card_limits.remind_once_a_day(backend, channel=notify_targets.admin_card_channel())
    access_failure.remind_open_failures()
    for key, options in missing_exhibits(backend=backend, user_id=user_id):
        send_owner_question(EXHIBIT_TEXT, key, options)
    return mirrored, len(rows)

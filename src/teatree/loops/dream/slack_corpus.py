"""Phase-1 member source: the owner's Slack DMs, as USER-turn pseudo-transcript lines.

:func:`teatree.loops.dream.replay.enumerate_members` globs ``~/.claude/projects`` —
Claude Code session transcripts, curated memories, task outputs. The owner ALSO instructs
the factory through a completely separate channel, a Slack DM, and that channel had no
member source at all: every correction ever typed there was invisible to the
Instruction-Compliance Accountant (:mod:`teatree.loops.dream.compliance`), whose entire
job is to learn from exactly those corrections. The detectors were never wrong — they
were pointed at a corpus that did not contain the evidence.

This module is the missing source and nothing downstream changes. A Slack member is an
ordinary :class:`~teatree.loops.dream.replay.TranscriptMember`, so
:func:`~teatree.loops.dream.transcript_extract.looks_like_user_correction`, the weight
ladder, batching, clustering, and the promote / escalate chain all reach it for free —
including the bare-reference withholding every published body already
passes through. No new redaction path is introduced here, deliberately: a Slack-derived
cluster is scrubbed by the SAME gate as a transcript-derived one, at the same chokepoint.

**People only, by a POSITIVE allowlist.** Factory-authored DMs are the agent's own
output, not instructions; mining them as a person's would have the accountant grading itself and would
let its own prose be attributed as an owner rule, so only a person's own messages are read. The allowlist is
the ``slack_user_id`` recorded per overlay in the DB ``overlays`` registry — the same field every other Slack
surface uses to answer "who owns this DM" (``t3 doctor check``: *the bot cannot DM or read its owner*) — plus
the registered admins and colleagues (:func:`~teatree.core.retention.owner_registry.registered_person_ids`).
It fails CLOSED: an unresolvable owner id enumerates NOTHING rather than falling back to
"everything that is not obviously the bot", because a denylist gets the dangerous case wrong
(a blank ``user_id``, a second app, a renamed bot all pass one).

**Window.** A scheduled pass reads the messages past the watermark on ``DreamRunMarker``
(the newest id below which every message was distilled), oldest first, and never one older
than the transcript retention age; the watermark moves only once those messages are
distilled, so an outage loses none and a message is never mined twice. A manual ``since``
reads every message since then and moves no watermark. A Slack DM is fresh drift, not
durable doctrine, so it never joins the always-re-read memory files. :data:`_MAX_ROWS`
bounds one pass; the rest waits past the watermark for the next one.

**Threading.** A Slack reply carries the thread ROOT's ts, never its parent's, so a thread
tree cannot be rebuilt from one row — and grouping BY thread would fragment the day's
conversation, which is the adjacency the repeated-user-turn keeper and any "the correction
follows the thing it corrects" reading depend on. Members are therefore grouped by UTC DAY
in ``received_at`` order, and ``thread_ts`` is stamped into the rendered envelope so the
provenance survives for a later consumer. It costs nothing in the prompt:
:func:`~teatree.loops.dream.transcript_extract.decode_transcript_line` renders only the
role and the text, so the envelope's extra keys never reach the distiller.
"""

import json
import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from pathlib import Path

from django.db.models import Exists, OuterRef, Q

from teatree.core.modelkit.source_reference import DM_SOURCE_ROOT
from teatree.core.models import DeferredQuestion, DreamRunMarker, PendingChatInjection
from teatree.core.models.pending_chat_injection import PendingChatInjectionQuerySet
from teatree.core.retention.owner_registry import configured_slack_owner_ids, registered_person_ids
from teatree.loops.dream._shared import SLACK_DM_KIND
from teatree.loops.dream.replay import TranscriptMember
from teatree.loops.dream.transcript_reads import SlackReadMark
from teatree.loops.dream.transcript_retention import SECONDS_PER_DAY, TRANSCRIPT_RETENTION_DAYS

logger = logging.getLogger(__name__)

#: The synthetic path root each rendered day-member is identified by. Nothing is written
#: to disk — the member carries its body inline — but the path is the member's IDENTITY:
#: the distiller prompt prints it as the snippet header and it feeds the deterministic
#: cluster key, so it must be stable and must name no secret.
_MEMBER_ROOT = Path(DM_SOURCE_ROOT)

#: The hard row bound on one pass's Slack query. Far above a direct-message channel's usual volume:
#: its job is to guarantee the source can never become unbounded work, not to shape the corpus.
_MAX_ROWS = 500


def render_turn(role: str, text: str, *, at: datetime, thread_ts: str = "") -> str:
    r"""Render one Slack message as a single transcript JSONL line of *role* (``user`` or ``assistant``).

    The shape is the Claude Code transcript envelope the rest of phase 1 already parses
    (``{"type": "user", "message": {"role": "user", "content": …}}``), because matching it
    is what makes every existing keeper work unchanged: the raw line satisfies the
    ``"(type|role)": "user"`` role gate the correction/ask detectors run on, and
    :func:`~teatree.loops.dream.transcript_extract.decode_transcript_line` flattens it to
    the same ``{"role": "user"} <text>`` form every other transcript line is reduced to.

    ``ensure_ascii=False`` so the raw line holds the real characters rather than
    ``\uXXXX`` escapes — the decoder would restore them anyway, but an un-escaped body is
    also legible to a scanner reading the raw form, and nothing downstream requires ASCII.
    """
    return json.dumps(
        {
            "type": role,
            "message": {"role": role, "content": text},
            "timestamp": at.isoformat(),
            "thread_ts": thread_ts,
        },
        ensure_ascii=False,
    )


def render_owner_turn(text: str, *, received_at: datetime, thread_ts: str) -> str:
    return render_turn("user", text, at=received_at, thread_ts=thread_ts)


def _unread_rows(since: datetime | None) -> PendingChatInjectionQuerySet:
    """Every row since *since*; or, for a scheduled pass, the rows past the watermark within the retention age.

    A row posted in a thread after a Slack card joined it is left out: the card member holds it with its card.
    """
    card_before = (
        DeferredQuestion.objects.exclude(slack_ts="")
        .filter(slack_channel=OuterRef("channel"), slack_ts__lt=OuterRef("slack_ts"))
        .filter(Q(thread_ts=OuterRef("thread_ts")) | Q(slack_ts=OuterRef("thread_ts")))
    )
    outside_cards = PendingChatInjection.objects.exclude(Exists(card_before), thread_ts__gt="")
    if since is not None:
        return outside_cards.filter(received_at__gte=since)
    rows = outside_cards.filter(pk__gt=DreamRunMarker.objects.slack_dm_watermark())
    oldest = datetime.now(tz=UTC) - timedelta(seconds=TRANSCRIPT_RETENTION_DAYS * SECONDS_PER_DAY)
    return rows.filter(received_at__gte=oldest)


def owner_slack_members(*, since: datetime | None) -> list[TranscriptMember]:
    """The owner's unread Slack DMs (or those at/after *since*), as one member per UTC day (newest first).

    Returns ``[]`` — never raises — when the owner's Slack identity is unresolvable or the
    window holds no owner-authored message. Each member carries its rendered body inline,
    so this reads the DB but writes nothing: the corpus gains the owner's instructions
    without gaining a second plaintext copy of the DM channel on disk.
    """
    owner_ids = configured_slack_owner_ids()
    if not owner_ids:
        logger.warning(
            "dream replay: no overlay records a slack_user_id, so the owner's Slack DMs are "
            "NOT in the replay corpus this pass (failing closed rather than mining unattributed "
            "messages). Set it with `t3 setup slack-bot`.",
        )
        return []

    unread = _unread_rows(since)
    rows = list(
        (unread.sent_by_owners(owner_ids) | unread.filter(user_id__in=registered_person_ids()))
        .order_by("pk")
        .values_list("pk", "text", "received_at", "thread_ts")[:_MAX_ROWS]
    )
    if len(rows) == _MAX_ROWS:
        logger.warning(
            "dream replay: the Slack member source hit its %d-row cap; the newer messages wait for the next pass.",
            _MAX_ROWS,
        )

    by_day: defaultdict[str, list[tuple[datetime, str]]] = defaultdict(list)
    ids: defaultdict[str, list[int]] = defaultdict(list)
    for message_id, text, received_at, thread_ts in rows:
        if not text.strip():
            continue
        moment = received_at.astimezone(UTC)
        day = moment.date().isoformat()
        by_day[day].append((moment, render_owner_turn(text, received_at=moment, thread_ts=thread_ts)))
        ids[day].append(message_id)

    members = [
        TranscriptMember(
            path=_MEMBER_ROOT / f"{day}.jsonl",
            kind=SLACK_DM_KIND,
            mtime=max(moment for moment, _ in turns).timestamp(),
            text="\n".join(line for _, line in sorted(turns, key=itemgetter(0))),
            mark=SlackReadMark(tuple(ids[day])) if since is None else None,
        )
        for day, turns in by_day.items()
    ]
    members.sort(key=lambda member: member.mtime, reverse=True)
    return members


__all__ = ["owner_slack_members", "render_owner_turn", "render_turn"]

"""The SessionStart hand-off pickup — drain the parked queue into a starting session.

The hand-off concern in one unit: the DB drain, its file-mirror fallback, and
the directive text a claimed hand-off becomes.

Failing open is the contract — a hand-off pickup must never block the
SessionStart directive — but failing open is not licence to fail SILENTLY.
An unimportable Django and a raising ``claim_handovers`` each yield an empty
payload, which alone would make a queue that never drains look like one that is
always empty. Every degradation therefore logs a WARNING naming the session and
the cause, then carries on.

The same conflation had a second, delivering half: the mirror was read
whenever the payload was falsy, so a DB that was read PERFECTLY and returned
nothing took the file path too. The mirror is now the bootstrap transport for a
process that cannot reach the DB, and nothing else.

Three states, and delivery on two of them:

1. **reachable and mine** — the drain's answer is the answer, empty or not.
2. **reachable but DIVERGED** — the DB opened, but it is not the DB the hand-off
    was written to (``resolve_data_dir`` auto-isolates per worktree while the
    mirror stays in the shared primary dir). Nothing is delivered and a
    WARNING says so; the mirror is deliberately NOT read, because an auto-isolated
    DB can legitimately BE the delivery DB, so reading the shared mirror would
    trade a silent miss for a wrong delivery.
3. **unreachable** — the mirror bootstraps the session, loudly.

A claim is handed back when the SessionStart write that carried it fails
(:class:`~hooks.scripts.session_start_delivery.StartClaims`): the claimed rows
are released, and a claimed mirror goes back unless a newer one replaced it.
"""

import contextlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from hooks.scripts.django_bootstrap import bootstrap_teatree_django
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.session_start_delivery import StartClaims

#: With no logging configured in a hook subprocess, ``logging``'s lastResort
#: handler writes WARNING and above to stderr — the hook layer's logging channel.
logger = logging.getLogger("teatree.hook_router")

_HANDOVER_DIRECTIVE = (
    "SESSION HAND-OFF RECEIVED{origin} — another session handed its full "
    "in-flight work to you. Read the durable-state snapshot below, then "
    "resume that work (re-derive identity, worktrees, open PRs, and the "
    "next action):\n\n{payload}"
)


def claim_session_handover(session_id: str, claims: StartClaims) -> str | None:
    """Claim every unclaimed hand-off for *session_id* as a directive, or ``None``.

    The zero-copy-paste takeover: a fresh / non-owner session picks up the
    hand-offs targeted AT it or parked for "next session" from the
    ``SessionHandover`` DB table, marks them claimed so they inject exactly once,
    and returns the payload to merge into the SessionStart ``additionalContext``.

    The DB is the DELIVERY SURFACE, so the XDG file mirror is read only when the
    DB was UNREACHABLE — never merely because the drain came back empty.
    Keying the fallback on an empty payload conflated "the queue is empty" with
    "the queue could not be read": on the measured incident the drain succeeded
    and returned nothing (all four rows were addressed to a slot alias no session
    can ever have), and the mirror's single ``latest.md`` pointer then delivered
    one stale hand-off while those four rows stayed unclaimed. A readable DB that
    yields nothing now delivers nothing and does not touch the mirror at all.
    """
    payload = ""
    from_session = ""
    db_readable = False
    if not session_id:
        logger.warning("session hand-off drain skipped: no session id on the SessionStart payload")
        return None
    if bootstrap_teatree_django():
        try:
            from teatree.core.handover import claim_handovers

            claimed_since = datetime.now(UTC)
            payload, from_session = claim_handovers(session_id)
            if payload:
                claims.add(lambda: _release_claimed_rows(session_id, claimed_since))
        except Exception:
            logger.warning(
                "session hand-off drain FAILED for session %s — the DB is UNREACHABLE, failing open to the "
                "file mirror; any parked hand-off stays unclaimed until this is fixed",
                session_id,
                exc_info=True,
            )
            payload = ""
        else:
            db_readable = True
    else:
        logger.warning(
            "session hand-off drain SKIPPED for session %s: teatree/Django is not importable by this hook "
            "interpreter, so the SessionHandover queue is UNREACHABLE; falling back to the file mirror",
            session_id,
        )

    if not db_readable:
        payload, from_session = claim_session_handover_from_file(claims)
        if payload:
            logger.warning(
                "session hand-off for session %s was delivered from the FILE MIRROR because the DB was "
                "UNREACHABLE — the mirror carries at most one hand-off, so any other pending row is still parked",
                session_id,
            )
    if not payload:
        return None
    origin = f" from session `{from_session}`" if from_session else ""
    return _HANDOVER_DIRECTIVE.format(origin=origin, payload=payload)


def _release_claimed_rows(session_id: str, since: datetime) -> None:
    try:
        from teatree.core.models import SessionHandover

        SessionHandover.objects.release_claims(session_id, since=since)
    except Exception:
        logger.warning(
            "the hand-offs session %s claimed were NOT released after its start failed", session_id, exc_info=True
        )


def _put_back_mirror(path: Path) -> None:
    """Restore a claimed mirror, unless a newer hand-off was mirrored since (a link never replaces one)."""
    claimed = path.with_name("latest.claimed.md")
    with contextlib.suppress(OSError):
        os.link(claimed, path)
        claimed.unlink()


def claim_session_handover_from_file(claims: StartClaims) -> tuple[str, str]:
    """Read the XDG mirror as a one-shot hand-off fallback, renaming it on claim.

    Returns ``(payload, from_session)`` or ``("", "")``. The mirror is the
    bootstrap path for a brand-new session that cannot reach the DB. To keep
    the file single-use (mirroring the DB ``claimed_at`` once-only contract)
    the claimed file is renamed to ``latest.claimed.md`` so a re-fired
    SessionStart does not re-inject it.
    """
    try:
        with teatree_src_on_path():
            from teatree.config import handover_mirror_path

            path = handover_mirror_path()
            text = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
            if not text:
                return "", ""
            with contextlib.suppress(OSError):
                path.replace(path.with_name("latest.claimed.md"))
                claims.add(lambda: _put_back_mirror(path))
    except Exception:
        logger.warning("session hand-off file-mirror read failed — no hand-off delivered", exc_info=True)
        return "", ""
    else:
        return text, ""


__all__ = ["claim_session_handover", "claim_session_handover_from_file"]

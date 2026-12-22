"""The record a claim commit carries in its message: who holds the claim, since when, and for how long."""

import json
import uuid
from typing import NotRequired, TypedDict, cast


class ClaimMeta(TypedDict):
    """The JSON payload carried in a claim commit's message."""

    work_key: str
    instance_id: str
    claimed_at: float
    ttl_seconds: float
    #: Random per-attempt token — guarantees a unique commit sha so two claimants
    #: never compute the same sha (which a plain push would report as success).
    nonce: str
    #: Minted by acquire and steal, written forward by every heartbeat; absent from pre-lineage records.
    lineage: NotRequired[str]


def new_meta(work_key: str, inst: str, claimed_at: float, ttl_seconds: float, *, lineage: str) -> ClaimMeta:
    return {
        "work_key": work_key,
        "instance_id": inst,
        "claimed_at": claimed_at,
        "ttl_seconds": ttl_seconds,
        "nonce": uuid.uuid4().hex,
        "lineage": lineage,
    }


def parse_meta(body: str) -> ClaimMeta | None:
    body = body.strip()
    if not body:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    return cast("ClaimMeta", data) if isinstance(data, dict) else None


def is_expired(meta: ClaimMeta | None, now: float) -> bool:
    if meta is None:
        return False  # unreadable metadata is never treated as expired — do not steal a claim we cannot read
    try:
        claimed_at = float(meta["claimed_at"])
        ttl = float(meta["ttl_seconds"])
    except (KeyError, TypeError, ValueError):
        return False
    return now >= claimed_at + ttl

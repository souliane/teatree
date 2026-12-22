"""The open and overdue obligation counts, as the ledger's status document and `full-status` both show them."""

import datetime as dt
from collections.abc import Mapping

from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_vocabulary import AskOrigin


def obligation_counts(now: dt.datetime) -> dict[str, int]:
    return {
        "open": OwnerAsk.objects.open().exclude(origin=AskOrigin.OWNER).count(),
        "overdue": OwnerAsk.objects.overdue(now).count(),
    }


def obligation_fields(counts: Mapping[str, int]) -> dict[str, int]:
    return {f"obligations_{name}": n for name, n in counts.items()}

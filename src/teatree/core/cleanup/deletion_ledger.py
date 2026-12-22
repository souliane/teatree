"""An append-only record of what the automatic reclaim deleted, one JSON line per deletion.

A line holds the path, its size, the verdict that allowed the deletion, the evidence for
it, the caller and the time. The ledger lives under the teatree data directory and is
never rotated by the reclaim itself. A caller checks :func:`ledger_writable` before it
deletes anything: no ledger, no deletion.
"""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from teatree.paths import data_dir_root

LEDGER_NAME = "deletion-ledger.jsonl"


@dataclass(frozen=True, slots=True)
class DeletionRecord:
    path: str
    size_bytes: int
    verdict: str
    evidence: str
    source: str
    at: str


def ledger_path() -> Path:
    return data_dir_root() / LEDGER_NAME


def ledger_writable() -> bool:
    """Whether a line can be appended now; a reclaim that cannot record does not delete."""
    try:
        target = ledger_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8"):
            return True
    except OSError:
        return False


def record_deletion(path: str | Path, *, size_bytes: int, verdict: str, evidence: str, source: str) -> DeletionRecord:
    """Append one line for a deletion and return it; raises ``OSError`` when the ledger cannot be written."""
    record = DeletionRecord(
        path=str(path),
        size_bytes=int(size_bytes),
        verdict=verdict,
        evidence=evidence,
        source=source,
        at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    target = ledger_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(record), sort_keys=True) + "\n")
    return record


def read_ledger(*, limit: int = 0) -> list[DeletionRecord]:
    """The recorded deletions, oldest first; the last *limit* when it is positive. Unreadable lines are skipped."""
    try:
        lines = ledger_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    records: list[DeletionRecord] = []
    for line in lines:
        try:
            records.append(DeletionRecord(**json.loads(line)))
        except (ValueError, TypeError):
            continue
    return records[-limit:] if limit > 0 else records


__all__ = ["LEDGER_NAME", "DeletionRecord", "ledger_path", "ledger_writable", "read_ledger", "record_deletion"]

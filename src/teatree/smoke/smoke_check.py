"""One check of the smoke ticket: what it exercises, the one object it may touch and what it reports."""

from dataclasses import dataclass

FILLED_AFTER_THE_MERGE = "Record this row as `not testable yet`: the worker fills it in after the merge."
AFTER_THE_MERGE_REQUEST = "Report row: it can only be checked once the merge request is open."
REPORT_ROW_RULE = (
    f"A check marked '{AFTER_THE_MERGE_REQUEST}' is never an acceptance criterion of the plan: the review before "
    "the merge request reports it and does not hold on it, and its rubric row still says whether it held, filled in "
    "once it can be measured."
)


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    capability: str
    act: str
    safe_object: str
    evidence: str
    later: str = ""
    after_merge_request: bool = False
    after_merge: bool = False
    #: The t3 verbs a slot-run check needs the worker's database or a stored credential for.
    worker_verbs: tuple[str, ...] = ()

    @property
    def marks(self) -> str:
        return f"\n   {AFTER_THE_MERGE_REQUEST}" if self.after_merge_request else ""

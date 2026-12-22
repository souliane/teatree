"""Persisted shapes for read-only backlog sweep dispatches and retries."""

from typing import NotRequired, TypedDict

from teatree.core.models.wait_types import TicketWait


class SweepDispatchWindow(TypedDict):
    task_id: int
    index: list[str]
    examined: list[str]
    external_count: int


class SweepFoldProposalRecord(TypedDict):
    folds: list[dict[str, str]]
    run_id: str


class SweepPendingRun(TypedDict):
    task_id: int
    run_id: str
    examined_count: int
    external_count: int
    folds: list[dict[str, str]]
    gaps: list[tuple[int, list[str]]]


class EndedWaitRead(TypedDict):
    at: str
    why: str
    wait: NotRequired[TicketWait | None]


class StartedTicketInvestigation(TypedDict):
    task: int
    at: str


class TicketSweepExtra(TypedDict, total=False):
    factory_started_ticket_investigation: StartedTicketInvestigation
    factory_started_ticket_ended_wait_read: EndedWaitRead
    sweep_dispatch_window: SweepDispatchWindow
    sweep_fold_proposals: dict[str, SweepFoldProposalRecord]
    sweep_pending_run: SweepPendingRun

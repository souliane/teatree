"""The commits a run made in its checkouts, pushed in this process through the stranded push's seam."""

import time
from dataclasses import dataclass

from teatree.core.models import Ticket, Worktree
from teatree.started_tickets import branch_replacement, merge_request_heads, push_job, stranded

READ_BACK_ATTEMPTS = 3
READ_BACK_PAUSE_SECONDS = 5.0


class PublishRefusedError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Published:
    pushes: tuple[push_job.Push, ...] = ()
    read_back: merge_request_heads.Carried | None = None

    def lines(self) -> list[str]:
        if not self.pushes:
            return ["nothing to push"]
        read_back = [] if self.read_back is None else [self._merge_request_line(self.read_back)]
        return [*map(_pushed_line, self.pushes), *read_back]

    @staticmethod
    def _merge_request_line(read: merge_request_heads.Carried) -> str:
        heads = ", ".join(read.heads)
        if read.carried:
            return f"merge request head {heads} carries every pushed commit"
        if read.heads:
            return f"merge request head {heads} does not carry every pushed commit yet"
        if read.unreadable:
            return f"merge request head unreadable: {read.unreadable}"
        return "no open merge request is recorded for this ticket"


def publish_unpushed(ticket: Ticket, *, replace: bool = False) -> Published:
    """Push what the ticket's checkouts hold on no remote, then read the merge request head back.

    Fast-forward only, unless *replace* asks for the pushed copy to be replaced by the local tip.
    """
    if job := push_job.push_in_flight(ticket.pk):
        msg = f"a push of this ticket's work is queued or running (job {job.id[:8]}); wait for it"
        raise PublishRefusedError(msg)
    requests = _unpushed(ticket, replace=replace)
    if not requests:
        return Published()
    pushes = push_job.push_now(ticket.pk, requests)["pushes"]
    if refused := [push for push in pushes if not push["landed"] and not push.get("review_wait")]:
        landed = [_pushed_line(push) for push in pushes if push["landed"]]
        raise PublishRefusedError("; ".join([*landed, *(f"{push['branch']}: {push['detail']}" for push in refused)]))
    landed = [push for push in pushes if push["landed"]]
    return Published(tuple(pushes), _read_back(ticket, landed) if landed else None)


def _pushed_line(push: push_job.Push) -> str:
    if push.get("review_wait"):
        return f"{push['branch']} {push['sha'][:12]} waits for its ticket's review of that head"
    return f"pushed {push['branch']} {push['pushed_sha']}"


def _server_copy(checkout: stranded.Checkout) -> str:
    held, failure = branch_replacement.server_copy(str(checkout.path), checkout.branch)
    if failure:
        msg = f"the remote of {checkout.branch} could not be read: {failure}"
        raise PublishRefusedError(msg)
    return held


def _unpushed(ticket: Ticket, *, replace: bool) -> list[push_job.Request]:
    requests: list[push_job.Request] = []
    for row in Worktree.objects.for_ticket(ticket).order_by("pk"):
        if (checkout := stranded.Checkout.from_row(row)) is None:
            continue
        reading = checkout.reading()
        if isinstance(reading, stranded.Unreadable):
            msg = f"the remote of {reading.branch} could not be read: {reading.failure}"
            raise PublishRefusedError(msg)
        if replace and (replaces := _server_copy(checkout)):
            request = push_job.Request(path=str(checkout.path), branch=checkout.branch, sha=checkout.head)
            requests.append(push_job.Request(**request, replaces=replaces))
        elif isinstance(reading, stranded.Unpushed):
            requests.append(push_job.Request(path=str(reading.path), branch=reading.branch, sha=reading.sha))
    return requests


def _read_back(ticket: Ticket, pushes: list[push_job.Push]) -> merge_request_heads.Carried:
    """The forge may lag the push by seconds, so the heads are read again a bounded number of times."""
    read = merge_request_heads.carried(ticket, pushes)
    for _ in range(READ_BACK_ATTEMPTS - 1):
        if read.carried or not (read.heads or read.unreadable):
            break
        time.sleep(READ_BACK_PAUSE_SECONDS)
        read = merge_request_heads.carried(ticket, pushes)
    return read

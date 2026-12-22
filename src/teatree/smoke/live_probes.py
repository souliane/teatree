"""The live control checks: the worker runs the real ``live`` verbs on the one task the ticket names.

Each check reads the exit code and the receipt the verb printed, so the verb's own mapping decides what passed.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import StringIO

from django.core.management import call_command

from teatree.core.management.commands.live import EXIT_OFFLINE, EXIT_REJECTED
from teatree.seam_default.registry import how_to_set_in_factory_entry
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.smoke.smoke_worker_checks import LIVE_TASK_SETTING
from teatree.smoke.worker_probes import RunContext

CANNED_TEXT = "Smoke test: note this line and carry on with your work."
_NO_TASK = ProbeResult(
    NOT_TESTABLE,
    "no live task named",
    f"While a planning or coding task runs, {how_to_set_in_factory_entry(LIVE_TASK_SETTING, '<task id>')}.",
)
_OFFLINE_FIX = "Read `t3 teatree live list` on the worker: no worker answered for that task on this host."
_REJECTED_FIX = "Read the receipt's code: the task has to be a running planning or implementing task."


@dataclass(frozen=True, slots=True)
class LiveRun:
    exit_code: int
    answer: object

    @property
    def receipt(self) -> Mapping[str, object]:
        return self.answer if isinstance(self.answer, dict) else {}

    @property
    def said(self) -> str:
        outcome, code = self.receipt.get("outcome"), self.receipt.get("code")
        return " ".join(str(part) for part in (f"exit {self.exit_code}", outcome, code) if part)


def run_live_verb(*argv: str) -> LiveRun:
    out, err = StringIO(), StringIO()
    try:
        call_command("live", *argv, "--json", stdout=out, stderr=err)
    except SystemExit as stop:
        exit_code = stop.code if isinstance(stop.code, int) else 1
    else:
        exit_code = 0
    return LiveRun(exit_code, json.loads(out.getvalue()) if out.getvalue().strip() else {})


def _verdict(decisive: LiveRun, said: str, *, passed: bool) -> ProbeResult:
    if decisive.exit_code == EXIT_OFFLINE:
        return ProbeResult(BLOCKED, f"live offline: {said}", _OFFLINE_FIX)
    return ProbeResult(WORKED, said) if passed else ProbeResult(FAILED, f"live rejected: {said}", _REJECTED_FIX)


def _on_the_task(context: RunContext, act: Callable[[str, str], ProbeResult]) -> ProbeResult:
    task = context.places.get(LIVE_TASK_SETTING, "")
    return act(task, f"smoke-{context.ticket.pk}") if task.isdecimal() else _NO_TASK


@dataclass(frozen=True, slots=True)
class LiveProbes:
    run: Callable[..., LiveRun] = run_live_verb

    def list_sessions(self, context: RunContext) -> ProbeResult:
        def act(task: str, _key: str) -> ProbeResult:
            listed = self.run("list")
            rows = listed.answer if isinstance(listed.answer, list) else []
            found = any(isinstance(row, dict) and row.get("task") == int(task) for row in rows)
            said = f"exit {listed.exit_code}, {len(rows)} sessions, the task is {'listed' if found else 'not listed'}"
            return _verdict(listed, said, passed=listed.exit_code == 0 and found)

        return _on_the_task(context, act)

    def inspect(self, context: RunContext) -> ProbeResult:
        def act(task: str, _key: str) -> ProbeResult:
            seen = self.run("inspect", task)
            said = f"exit {seen.exit_code}, state {seen.receipt.get('state', 'not read')}"
            return _verdict(seen, said, passed=seen.exit_code == 0)

        return _on_the_task(context, act)

    def steer(self, context: RunContext) -> ProbeResult:
        def act(task: str, key: str) -> ProbeResult:
            argv = ("steer", task, "--text", CANNED_TEXT, "--command-id", f"{key}-steer")
            first, repeat = self.run(*argv), self.run(*argv)
            same = repeat.answer == first.answer
            said = f"{first.said}; the repeat with the same command id gave {'the same' if same else 'another'} receipt"
            accepted = first.exit_code == 0 and first.receipt.get("outcome") == "accepted_current_turn"
            return _verdict(first, said, passed=accepted and same)

        return _on_the_task(context, act)

    def follow_up(self, context: RunContext) -> ProbeResult:
        def act(task: str, key: str) -> ProbeResult:
            sent = self.run("follow-up", task, "--text", CANNED_TEXT, "--command-id", f"{key}-follow-up")
            accepted = sent.exit_code == 0 and sent.receipt.get("outcome") == "accepted_new_turn"
            return _verdict(sent, sent.said, passed=accepted)

        return _on_the_task(context, act)

    def pause(self, context: RunContext) -> ProbeResult:
        def act(task: str, key: str) -> ProbeResult:
            paused = self.run("pause", task, "--command-id", f"{key}-pause")
            return _verdict(
                paused, paused.said, passed=paused.exit_code == 0 and paused.receipt.get("outcome") == "paused"
            )

        return _on_the_task(context, act)

    def resume(self, context: RunContext) -> ProbeResult:
        def act(task: str, _key: str) -> ProbeResult:
            first, again = self.run("resume", task), self.run("resume", task)
            released = first.exit_code == 0 and first.receipt.get("outcome") == "resumed"
            refused = again.exit_code == EXIT_REJECTED and again.receipt.get("code") == "not_paused"
            return _verdict(first, f"{first.said}; a second resume: {again.said}", passed=released and refused)

        return _on_the_task(context, act)

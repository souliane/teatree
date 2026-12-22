"""The live control checks read the exit code and the receipt of the real verb, run on the one task the ticket names."""

from dataclasses import fields

from teatree.core.models import Ticket
from teatree.seam_default.registry import how_to_set_in_factory_entry
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.live_probes import CANNED_TEXT, LiveProbes, LiveRun
from teatree.smoke.smoke_blockers import match
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED
from teatree.smoke.smoke_ticket import Places
from teatree.smoke.smoke_worker_checks import LIVE_TASK_SETTING, WORKER_RUN_CHECKS
from teatree.smoke.worker_probes import RunContext

_CONTEXT = RunContext(Ticket(pk=5), {"smoke_live_task": "41"})
_UNNAMED = RunContext(Ticket(pk=5), {"smoke_live_task": ""})
_LIVE_IDS = ("live-list", "live-inspect", "live-steer", "live-follow-up", "live-pause", "live-resume")


class Verbs:
    def __init__(self, *answers: LiveRun) -> None:
        self.answers = list(answers)
        self.ran: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> LiveRun:
        self.ran.append(argv)
        return self.answers[min(len(self.ran), len(self.answers)) - 1]


def _receipt(outcome: str, code: str | None = None, command_id: str = "") -> dict[str, object]:
    return {"command_id": command_id, "task": 41, "outcome": outcome, "code": code, "mode": "active"}


def _all(probes: LiveProbes) -> tuple:
    return (probes.list_sessions, probes.inspect, probes.steer, probes.follow_up, probes.pause, probes.resume)


def test_the_six_checks_are_registered_in_the_order_they_have_to_run() -> None:
    assert tuple(check_id for check_id in WORKER_CHECKS if check_id.startswith("live-")) == _LIVE_IDS


def test_a_listed_task_works_and_the_evidence_is_counts_only() -> None:
    verbs = Verbs(LiveRun(0, [{"task": 7}, {"task": 41}]))

    answer = LiveProbes(verbs).list_sessions(_CONTEXT)

    assert (answer.result, answer.evidence) == (WORKED, "exit 0, 2 sessions, the task is listed")
    assert verbs.ran == [("list",)]


def test_a_task_that_is_not_listed_fails() -> None:
    answer = LiveProbes(Verbs(LiveRun(0, [{"task": 7}]))).list_sessions(_CONTEXT)

    assert (answer.result, answer.evidence) == (FAILED, "live rejected: exit 0, 1 sessions, the task is not listed")


def test_no_answering_worker_is_blocked_as_offline_never_failed() -> None:
    for check in _all(LiveProbes(Verbs(LiveRun(5, {})))):
        answer = check(_CONTEXT)

        assert answer.result == BLOCKED
        assert match(answer.evidence).key == "live-offline"


def test_no_named_task_is_not_testable_yet_with_the_exact_command_and_no_verb_runs() -> None:
    verbs = Verbs(LiveRun(0, {}))

    for check in _all(LiveProbes(verbs)):
        answer = check(_UNNAMED)

        assert (answer.result, answer.evidence) == (NOT_TESTABLE, "no live task named")
        assert how_to_set_in_factory_entry("smoke_live_task", "<task id>") in answer.fix
    assert verbs.ran == []


def test_the_place_the_live_probes_read_is_a_field_of_the_places_the_follow_up_hands_them() -> None:
    assert LIVE_TASK_SETTING in {field.name for field in fields(Places)}


def test_each_live_row_says_the_task_id_is_read_when_the_worker_runs_so_one_typed_in_early_is_likely_stale() -> None:
    acts = {check.id: check.act for check in WORKER_RUN_CHECKS if check.id in _LIVE_IDS}

    assert set(acts) == set(_LIVE_IDS)
    assert all("still running when the worker reads it after the merge" in act for act in acts.values())


def test_inspect_reports_the_state() -> None:
    answer = LiveProbes(Verbs(LiveRun(0, {"mode": "passive", "task": 41, "state": "running"}))).inspect(_CONTEXT)

    assert (answer.result, answer.evidence) == (WORKED, "exit 0, state running")


def test_a_steer_is_sent_twice_with_one_command_id_and_the_repeat_returns_the_first_receipt() -> None:
    receipt = _receipt("accepted_current_turn", command_id="smoke-5-steer")
    verbs = Verbs(LiveRun(0, receipt), LiveRun(0, dict(receipt)))

    answer = LiveProbes(verbs).steer(_CONTEXT)

    assert answer.result == WORKED
    assert answer.evidence == "exit 0 accepted_current_turn; the repeat with the same command id gave the same receipt"
    assert verbs.ran == [("steer", "41", "--text", CANNED_TEXT, "--command-id", "smoke-5-steer")] * 2


def test_a_repeat_that_returns_another_receipt_fails() -> None:
    verbs = Verbs(
        LiveRun(0, _receipt("accepted_current_turn", command_id="a")),
        LiveRun(0, _receipt("accepted_current_turn", command_id="b")),
    )

    assert LiveProbes(verbs).steer(_CONTEXT).result == FAILED


def test_a_rejected_steer_and_an_unknown_delivery_both_fail_with_their_exit_code() -> None:
    rejected = LiveProbes(Verbs(LiveRun(3, _receipt("rejected", "not_steerable")))).steer(_CONTEXT)
    unknown = LiveProbes(Verbs(LiveRun(4, _receipt("unknown_delivery")))).steer(_CONTEXT)

    assert rejected.result == unknown.result == FAILED
    assert rejected.evidence.startswith("live rejected: exit 3 rejected not_steerable")
    assert unknown.evidence.startswith("live rejected: exit 4 unknown_delivery")
    assert match(rejected.evidence).key == "live-rejected"


def test_a_follow_up_works_only_as_a_new_turn() -> None:
    new_turn = LiveProbes(Verbs(LiveRun(0, _receipt("accepted_new_turn")))).follow_up(_CONTEXT)
    not_idle = LiveProbes(Verbs(LiveRun(3, _receipt("rejected", "not_idle")))).follow_up(_CONTEXT)

    assert (new_turn.result, new_turn.evidence) == (WORKED, "exit 0 accepted_new_turn")
    assert (not_idle.result, not_idle.evidence) == (FAILED, "live rejected: exit 3 rejected not_idle")


def test_a_pause_works_when_the_receipt_says_paused() -> None:
    verbs = Verbs(LiveRun(0, _receipt("paused")))

    answer = LiveProbes(verbs).pause(_CONTEXT)

    assert (answer.result, answer.evidence) == (WORKED, "exit 0 paused")
    assert verbs.ran == [("pause", "41", "--command-id", "smoke-5-pause")]


def test_a_resume_works_when_the_first_releases_and_the_second_is_refused_as_not_paused() -> None:
    verbs = Verbs(LiveRun(0, _receipt("resumed")), LiveRun(3, _receipt("rejected", "not_paused")))

    answer = LiveProbes(verbs).resume(_CONTEXT)

    assert answer.result == WORKED
    assert answer.evidence == "exit 0 resumed; a second resume: exit 3 rejected not_paused"


def test_a_second_resume_that_is_also_accepted_fails() -> None:
    verbs = Verbs(LiveRun(0, _receipt("resumed")), LiveRun(0, _receipt("resumed")))

    assert LiveProbes(verbs).resume(_CONTEXT).result == FAILED

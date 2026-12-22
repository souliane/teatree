"""A registered condition answers passed, failed or unknown from what the forge, the loops and the clock say now."""

import datetime as dt
from pathlib import Path
from unittest.mock import patch

import httpx
from django.test import TestCase

from teatree.core.models import Loop
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.self_update_ci import CiVerdict
from teatree.owner_asks import conditions
from teatree.owner_asks.conditions import Outcome
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError, ScannerErrorClass

NOW = dt.datetime(2026, 11, 25, 9, 0, tzinfo=dt.UTC)
MERGE_REQUEST = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/9"
ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/issues/12"
MERGED = {"state": "merged", "merge_commit_sha": "c" * 40, "sha": "b" * 40}
GENERATION = "d" * 40
COMPARE_URL = (
    "https://gitlab.com/api/v4/projects/example-group%2Ftooling%2Fexample-factory/repository/compare"
    f"?from={GENERATION}&to={'c' * 40}"
)
_CREDENTIAL = "fixture-read-access"
_TOKEN = ForgeTokenResolution(
    credential="gitlab_token", overlay_name=FACTORY_OVERLAY, state=ForgeTokenState.TOKEN, token=_CREDENTIAL
)


def _unreadable() -> ScannerError:
    return ScannerError(scanner="owner-asks", error_class=ScannerErrorClass.NETWORK, detail="the forge did not answer")


def _outcome(name: str, **args: object) -> Outcome:
    return conditions.evaluate(name, args, NOW).outcome


class TestADateIsReachedOnItsDay(TestCase):
    def test_it_fails_the_day_before_and_passes_from_the_day_itself(self) -> None:
        assert _outcome("date_reached", date="2026-11-26") is Outcome.FAILED
        assert _outcome("date_reached", date="2026-11-25") is Outcome.PASSED
        assert _outcome("date_reached", date="2026-11-18") is Outcome.PASSED


class TestUnknownNeverPasses(TestCase):
    def test_a_name_nothing_registered_is_unknown_and_so_is_an_argument_it_cannot_read(self) -> None:
        assert _outcome("deploy_is_nice") is Outcome.UNKNOWN
        assert _outcome("date_reached") is Outcome.UNKNOWN
        assert _outcome("date_reached", date="next week") is Outcome.UNKNOWN
        assert _outcome("date_reached", date=20261125) is Outcome.UNKNOWN

    def test_registration_names_what_is_missing(self) -> None:
        assert "no condition named" in conditions.refusal("deploy_is_nice", {})
        assert "needs date" in conditions.refusal("date_reached", {})
        assert conditions.refusal("date_reached", {"date": "2026-11-25"}) == ""


class TestAMergeRequestIsMerged(TestCase):
    def _outcome_with(self, answer: object) -> Outcome:
        side_effect = answer if isinstance(answer, Exception) else None
        with (
            patch("teatree.owner_asks.conditions.resolve_url_token", return_value=_TOKEN),
            patch(
                "teatree.owner_asks.conditions.read_merge_request",
                return_value=None if side_effect else answer,
                side_effect=side_effect,
            ),
        ):
            return _outcome("mr_merged", url=MERGE_REQUEST)

    def test_merged_passes_opened_fails_and_an_unreadable_forge_is_unknown(self) -> None:
        assert self._outcome_with(MERGED) is Outcome.PASSED
        assert self._outcome_with({"state": "opened", "sha": "b" * 40}) is Outcome.FAILED
        assert self._outcome_with(_unreadable()) is Outcome.UNKNOWN
        assert self._outcome_with({"title": "no state"}) is Outcome.UNKNOWN

    def test_a_url_that_is_no_merge_request_or_has_no_read_token_is_unknown(self) -> None:
        assert _outcome("mr_merged", url="https://example.com/nothing") is Outcome.UNKNOWN
        absent = ForgeTokenResolution(
            credential="gitlab_token", overlay_name=FACTORY_OVERLAY, state=ForgeTokenState.UNSET, token=""
        )
        with patch("teatree.owner_asks.conditions.resolve_url_token", return_value=absent):
            assert _outcome("mr_merged", url=MERGE_REQUEST) is Outcome.UNKNOWN


class TestAMergeIsInTheDeployedGeneration(TestCase):
    def _outcome_with(self, merged: object, compared: object, *, generation: str = GENERATION) -> Outcome:
        with (
            patch("teatree.owner_asks.conditions.current_generation", return_value=generation),
            patch("teatree.owner_asks.conditions.resolve_url_token", return_value=_TOKEN),
            patch("teatree.owner_asks.conditions.read_merge_request", return_value=merged),
            patch("teatree.owner_asks.conditions.commits_not_in", return_value=compared) as asked,
        ):
            outcome = _outcome("merged_deployed_read_back", url=MERGE_REQUEST)
        if generation and isinstance(merged, dict) and merged.get("state") == "merged":
            assert asked.call_args.kwargs["generation"] == generation
            assert asked.call_args.kwargs["merge_sha"] == "c" * 40
        return outcome

    def test_it_passes_only_when_the_merge_commit_is_reachable_from_the_generation_the_worker_runs(self) -> None:
        assert self._outcome_with(MERGED, []) is Outcome.PASSED
        assert self._outcome_with(MERGED, ["c" * 40]) is Outcome.FAILED

    def test_a_merge_request_still_open_fails_without_asking_the_forge_to_compare(self) -> None:
        assert self._outcome_with({"state": "opened", "sha": "b" * 40}, []) is Outcome.FAILED

    def test_a_worker_that_runs_no_image_generation_cannot_say_and_so_is_unknown(self) -> None:
        assert self._outcome_with(MERGED, [], generation="") is Outcome.UNKNOWN

    def test_a_compare_the_forge_did_not_answer_is_unknown(self) -> None:
        assert self._outcome_with(MERGED, None) is Outcome.UNKNOWN


class TestTheDeployedGenerationIsComparedOnTheForgeWire(TestCase):
    def _read(self, compare_answer: object) -> tuple[Outcome, list[str]]:
        asked: list[str] = []

        def answer(url: str, **_: object) -> httpx.Response:
            asked.append(url)
            found = isinstance(compare_answer, dict) and url == COMPARE_URL
            return httpx.Response(
                200 if found else 404, json=compare_answer if found else {}, request=httpx.Request("GET", url)
            )

        with (
            patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(answer)),
            patch("teatree.owner_asks.conditions.trusted_forge_base", return_value="https://gitlab.com/api/v4"),
            patch("teatree.owner_asks.conditions.current_generation", return_value=GENERATION),
            patch("teatree.owner_asks.conditions.resolve_url_token", return_value=_TOKEN),
            patch("teatree.owner_asks.conditions.read_merge_request", return_value=MERGED),
        ):
            return _outcome("merged_deployed_read_back", url=MERGE_REQUEST), asked

    def test_the_forge_is_asked_for_the_commits_between_the_generation_and_the_merge(self) -> None:
        _outcome_read, asked = self._read({"commits": []})

        assert asked == [COMPARE_URL]

    def test_a_merge_commit_the_forge_lists_as_missing_fails_and_an_empty_list_passes(self) -> None:
        assert self._read({"commits": [{"id": "c" * 40}]})[0] is Outcome.FAILED
        assert self._read({"commits": []})[0] is Outcome.PASSED

    def test_an_answer_with_no_commit_list_is_unknown(self) -> None:
        assert self._read({"diffs": []})[0] is Outcome.UNKNOWN


class TestTheDefaultBranchIsGreen(TestCase):
    def _outcome_with(self, verdict: CiVerdict) -> Outcome:
        with patch("teatree.owner_asks.conditions.ForgeMainCiStatus") as status:
            status.return_value.verdict.return_value = verdict
            outcome = _outcome("default_branch_green", repo="/srv/example-factory")
        status.return_value.verdict.assert_called_once_with(repo=Path("/srv/example-factory"))
        return outcome

    def test_green_passes_red_fails_and_anything_undecided_is_unknown(self) -> None:
        assert self._outcome_with(CiVerdict.GREEN) is Outcome.PASSED
        assert self._outcome_with(CiVerdict.RED) is Outcome.FAILED
        assert self._outcome_with(CiVerdict.PENDING) is Outcome.UNKNOWN
        assert self._outcome_with(CiVerdict.UNKNOWN) is Outcome.UNKNOWN


class TestAnIssueIsClosed(TestCase):
    def _outcome_with(self, answer: object) -> Outcome:
        side_effect = answer if isinstance(answer, Exception) else None
        with patch(
            "teatree.owner_asks.conditions.read_issue",
            return_value=None if side_effect else answer,
            side_effect=side_effect,
        ):
            return _outcome("issue_closed", url=ISSUE)

    def test_closed_passes_opened_fails_and_an_unreadable_issue_is_unknown(self) -> None:
        assert self._outcome_with({"state": "closed"}) is Outcome.PASSED
        assert self._outcome_with({"state": "opened"}) is Outcome.FAILED
        assert self._outcome_with({"title": "no state"}) is Outcome.UNKNOWN
        assert self._outcome_with(ValueError("not json")) is Outcome.UNKNOWN


class TestALoopRanSince(TestCase):
    def test_a_loop_that_executed_without_advancing_its_cadence_satisfies_the_watch(self) -> None:
        Loop.objects.create(name="retry_probe", script="x", delay_seconds=60, last_run_at=NOW - dt.timedelta(days=3))
        Loop.objects.mark_attempted("retry_probe", NOW)
        assert _outcome("loop_ran_since", loop="retry_probe", since=NOW.date().isoformat()) is Outcome.PASSED

    def test_a_future_cadence_stamp_is_not_proof_that_the_loop_ran(self) -> None:
        Loop.objects.create(
            name="future_probe", script="x", delay_seconds=60, last_run_at=NOW + dt.timedelta(seconds=1)
        )
        assert _outcome("loop_ran_since", loop="future_probe", since=NOW.date().isoformat()) is Outcome.UNKNOWN

    def test_trailing_garbage_cannot_turn_a_watch_date_into_a_pass(self) -> None:
        Loop.objects.create(name="date_probe", script="x", delay_seconds=60, last_run_at=NOW)
        assert _outcome("loop_ran_since", loop="date_probe", since="2026-11-25-not-confirmed") is Outcome.UNKNOWN

    def test_the_watch_day_uses_the_observation_timezone(self) -> None:
        local_midnight = dt.datetime(2026, 11, 25, tzinfo=dt.timezone(dt.timedelta(hours=2)))
        Loop.objects.create(name="midnight_probe", script="x", delay_seconds=60, last_run_at=local_midnight)
        verdict = conditions.evaluate(
            "loop_ran_since", {"loop": "midnight_probe", "since": "2026-11-25"}, local_midnight
        )
        assert verdict.outcome is Outcome.PASSED

    def test_a_run_after_the_day_passes_an_older_one_fails_and_a_loop_nobody_registered_is_unknown(self) -> None:
        Loop.objects.create(name="probe_loop", script="x", delay_seconds=60, last_run_at=NOW - dt.timedelta(days=2))

        assert _outcome("loop_ran_since", loop="probe_loop", since="2026-11-20") is Outcome.PASSED
        assert _outcome("loop_ran_since", loop="probe_loop", since="2026-11-24") is Outcome.FAILED
        assert _outcome("loop_ran_since", loop="no_such_loop", since="2026-11-20") is Outcome.UNKNOWN

# test-path: cross-cutting — drives a thread resolve through the write guard into the e2e gate's armed-merge release.
"""An e2e-held merge a person armed is never cancelled; only the train car the factory itself joined leaves."""

import os
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.core.models import PullRequest, Ticket
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.deployment_mode import MODE_SETTING, PERSONAL_ACTIONS_SETTING, SWITCHES
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.forge_writes.guard import ForgeWriteRefusedError
from teatree.merge_gates.merge_e2e import release_armed_merge
from teatree.merge_gates.own_mr_head import ListedJudge, judged_at_open_head
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from tests._declared_repos import RULED_ACTIONS, declaring, entry
from tests._forge_write_kit import FakeGitLab, FakeSlackLog
from tests._merge_chain_fixtures import record_plan

CLIENT = "example-group/example-client"
BACKEND = "example-group/example-product"
PR_ID = 7
HEAD = "a" * 40
URL = f"https://gitlab.com/{CLIENT}/-/merge_requests/{PR_ID}"
RESOLVE = f"projects/{CLIENT.replace('/', '%2F')}/merge_requests/{PR_ID}/discussions/d1"
CANCEL = f"/merge_requests/{PR_ID}/cancel_merge_when_pipeline_succeeds"
HELD = "the e2e gate holds the armed merge"
NEVER_A_PERSONS = "never a merge a person armed"
CANCEL_ROUTE = f"projects/{CLIENT.replace('/', '%2F')}{CANCEL}"
FACTORY_CAR = 501


def _project_read(request: httpx.Request) -> bool:
    return "/" not in request.url.raw_path.decode().split("?", 1)[0].split("/projects/", 1)[-1]


class _ArmedRequest(FakeGitLab):
    def __init__(self) -> None:
        super().__init__(author="the-owner", login="the-owner")
        self.armed = True
        self.changed = ["libs/feature/a.component.html"]
        self.readable = True
        self.riding = False
        self.car_id = 0
        self.car_readable = True
        self.car_json = True
        self.head = HEAD
        self.head_after_diff: str | None = None
        self.state: str | None = "opened"

    def _transport(self, request: httpx.Request) -> httpx.Response:
        car_read = request.method == "GET" and "/merge_trains/merge_requests/" in request.url.path
        if car_read and not self.car_readable:
            self.requests.append(request)
            return httpx.Response(httpx.codes.BAD_GATEWAY, json={}, request=request)
        if car_read and not self.car_json:
            self.requests.append(request)
            return httpx.Response(httpx.codes.OK, text="<html>no car here</html>", request=request)
        if not self.readable and request.method == "GET" and not _project_read(request):
            self.requests.append(request)
            return httpx.Response(httpx.codes.BAD_GATEWAY, json={}, request=request)
        return super()._transport(request)

    def _answer(self, method: str, route: str, payload: dict[str, object]) -> Any:
        if method == "GET" and "/merge_trains/merge_requests/" in route:
            return {"id": self.car_id, "status": "idle"} if self.riding else {}
        if route.endswith("/diffs"):
            if self.head_after_diff is not None:
                self.head = self.head_after_diff
            return [{"new_path": path, "old_path": path} for path in self.changed]
        if method == "GET" and route.startswith("projects/") and "/" not in route.removeprefix("projects/"):
            return {"id": 42, "path_with_namespace": CLIENT, "merge_trains_enabled": self.riding}
        return super()._answer(method, route, payload)

    def _item(self, kind: str, iid: int) -> dict[str, object]:
        detail = super()._item(kind, iid) | {
            "sha": self.head,
            "draft": False,
            "merge_when_pipeline_succeeds": self.armed,
        }
        if self.state is None:
            detail.pop("state", None)
        else:
            detail["state"] = self.state
        return detail

    def sent(self) -> list[str]:
        return [request.url.raw_path.decode().split("?", 1)[0] for request in self.writes]


class _ArmedMergeCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {MODE_SETTING: "personal"}))
        for name in SWITCHES:
            os.environ.pop(name, None)
        self.enterContext(
            declaring(
                [
                    entry("client", CLIENT, mandatory_e2e=True, actions=list(RULED_ACTIONS)),
                    entry("product", BACKEND, actions=list(RULED_ACTIONS)),
                ]
            )
        )
        self.gitlab = self.enterContext(_ArmedRequest())
        self.enterContext(patch("teatree.forge_writes.log_line.messaging_from_overlay", return_value=FakeSlackLog()))
        self.enterContext(patch("teatree.core.send_proxy.destination_allowed", return_value=True))
        token = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.TOKEN, token="owner-fixture")
        self.enterContext(patch("teatree.forge_client.gitlab_merge_request.resolve_url_token", return_value=token))
        self.told = self.enterContext(patch("teatree.merge_gates.merge_e2e.notify_user"))
        self.ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY, issue_url=f"https://gitlab.com/{CLIENT}/-/issues/5"
        )
        PullRequest.objects.create(ticket=self.ticket, url=URL, repo=CLIENT, iid=str(PR_ID))

    @staticmethod
    def resolve() -> None:
        GitLabHTTPClient(token="owner-fixture").put_json(RESOLVE, {"resolved": True})

    def factory_joined(self, car: int | str = FACTORY_CAR) -> None:
        joined = {"head": HEAD, "digest": "the digest of the scanned text", "car": str(car)}
        Ticket.objects.filter(pk=self.ticket.pk).update(
            extra={"merge_train_scanned_text": {f"{CLIENT}#{PR_ID}": joined}}
        )

    def ride(self, car_id: int) -> None:
        self.gitlab.armed = False
        self.gitlab.riding = True
        self.gitlab.car_id = car_id

    def cancels(self) -> int:
        return sum(path.endswith(CANCEL) for path in self.gitlab.sent())

    def assert_left_armed_and_told(self) -> None:
        assert not any(path.endswith(CANCEL) for path in self.gitlab.sent())
        [told] = self.told.call_args_list
        assert URL in told.args[0]
        assert HEAD[:8] in told.args[0]
        assert "left in place" in told.args[0]
        assert "does not know the armed merge as its own" in told.args[0]
        assert "a person armed" not in told.args[0]


class TestAThreadIsNotResolvedWhileTheGateHoldsAnArmedMerge(_ArmedMergeCase):
    def test_an_armed_request_with_no_state_is_not_resolved(self) -> None:
        self.gitlab.state = None

        with pytest.raises(ForgeWriteRefusedError, match="state"):
            self.resolve()

        assert self.gitlab.writes == []

    def test_an_armed_request_with_an_unknown_state_is_not_resolved(self) -> None:
        self.gitlab.state = "unrecognized"

        with pytest.raises(ForgeWriteRefusedError, match="state"):
            self.resolve()

        assert self.gitlab.writes == []

    def test_a_confirmed_closed_request_does_not_need_a_merge_head_to_resolve_a_thread(self) -> None:
        self.gitlab.state = "closed"
        self.gitlab.head = ""

        self.resolve()

        assert len(self.gitlab.writes) == 1
        assert not any(path.endswith(CANCEL) for path in self.gitlab.sent())

    def test_an_armed_request_without_a_head_is_not_resolved(self) -> None:
        self.gitlab.head = ""

        with pytest.raises(ForgeWriteRefusedError, match="head"):
            self.resolve()

        assert self.gitlab.writes == []

    def test_an_armed_request_whose_head_moves_during_the_diff_read_is_not_resolved(self) -> None:
        self.gitlab.changed = ["README.md"]
        self.gitlab.head_after_diff = "b" * 40

        with pytest.raises(ForgeWriteRefusedError, match="head"):
            self.resolve()

        assert self.gitlab.writes == []

    def test_an_owned_request_with_no_covered_list_stays_armed_and_its_run_is_queued(self) -> None:
        os.environ.pop(MODE_SETTING)
        record_plan(self.ticket)
        overlay = DefaultOverlay()
        with (
            patch("teatree.core.overlay_loader._discover_overlays", return_value={FACTORY_OVERLAY: overlay}),
            patch.object(type(overlay), "mandatory_e2e_repo_slugs", return_value=()),
        ):
            assert release_armed_merge(URL)

        assert self.ticket.e2e_task_at(HEAD) is not None
        self.assert_left_armed_and_told()

    def test_an_unreadable_action_list_holds_an_armed_request_without_cancelling_it(self) -> None:
        os.environ[PERSONAL_ACTIONS_SETTING] = "unknown-action"
        self.gitlab.changed = ["README.md"]

        assert release_armed_merge(URL)

        self.assert_left_armed_and_told()

    def test_an_unreadable_scope_holds_an_armed_request_without_cancelling_it(self) -> None:
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", side_effect=ValueError("scope unavailable")):
            assert release_armed_merge(URL)

        self.assert_left_armed_and_told()

    def test_the_resolve_is_refused_and_the_owner_is_told(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=HELD):
            self.resolve()

        assert self.gitlab.writes == []
        self.assert_left_armed_and_told()

    def test_a_follow_up_issue_that_resolves_a_thread_is_refused_too(self) -> None:
        issue = {"title": "Non-blocking points", "merge_request_to_resolve_discussions_of": PR_ID}
        with (
            patch("teatree.core.issue_writes.issue_origin.may_open_an_issue", return_value=True),
            pytest.raises(ForgeWriteRefusedError, match=HELD),
        ):
            GitLabHTTPClient(token="owner-fixture").post_json(f"projects/{CLIENT.replace('/', '%2F')}/issues", issue)

        assert self.gitlab.writes == []
        self.assert_left_armed_and_told()

    def test_a_request_riding_its_merge_train_stays_on_it(self) -> None:
        self.ride(FACTORY_CAR)

        with pytest.raises(ForgeWriteRefusedError, match=HELD):
            self.resolve()

        self.assert_left_armed_and_told()

    def test_a_head_whose_published_run_serves_its_diff_resolves_and_stays_armed(self) -> None:
        self.gitlab.changed = ["api/serializers.py"]
        E2eMandatoryRun.objects.create(
            ticket=self.ticket, head_sha=HEAD, spec="e2e/a.spec.ts", result="green", posted_url=f"{URL}#note_1"
        )

        self.resolve()

        assert len(self.gitlab.writes) == 1
        assert not any(path.endswith(CANCEL) for path in self.gitlab.sent())
        self.told.assert_not_called()

    def test_a_thread_resolves_when_nothing_is_armed(self) -> None:
        self.gitlab.armed = False

        self.resolve()

        assert len(self.gitlab.writes) == 1
        self.told.assert_not_called()

    def test_an_unreadable_request_is_not_resolved(self) -> None:
        self.gitlab.readable = False

        with pytest.raises(ForgeWriteRefusedError, match="armed to merge could not be read"):
            self.resolve()

        assert self.gitlab.writes == []


class TestAPersonsReArmAtTheHeadTheFactoryJoinedStaysArmed(_ArmedMergeCase):
    """The factory's train join at HEAD recorded its car; that car left and a person re-armed the same head."""

    def setUp(self) -> None:
        super().setUp()
        self.factory_joined()

    def test_the_resolve_is_refused_and_the_armed_merge_is_not_cancelled(self) -> None:
        with pytest.raises(ForgeWriteRefusedError, match=HELD):
            self.resolve()

        assert self.gitlab.writes == []
        self.assert_left_armed_and_told()

    def test_a_new_car_at_the_same_head_stays_on_the_train(self) -> None:
        self.ride(FACTORY_CAR + 1)

        assert release_armed_merge(URL)

        self.assert_left_armed_and_told()

    def test_the_car_of_a_factory_join_whose_car_was_not_read_stays_on_the_train(self) -> None:
        self.factory_joined(car="")
        self.ride(FACTORY_CAR)

        assert release_armed_merge(URL)

        self.assert_left_armed_and_told()


class TestTheFactorysOwnCarLeavesTheTrainWhenTheGateHoldsIt(_ArmedMergeCase):
    def setUp(self) -> None:
        super().setUp()
        self.factory_joined()
        self.ride(FACTORY_CAR)

    def assert_cancelled_and_told(self) -> None:
        assert self.cancels() == 1
        [told] = self.told.call_args_list
        assert URL in told.args[0]
        assert "took its own car off" in told.args[0]

    def test_a_refused_gate_takes_the_car_off_and_the_thread_resolves(self) -> None:
        self.resolve()

        assert [path.rpartition("/")[2] for path in self.gitlab.sent()] == [CANCEL.rpartition("/")[2], "d1"]
        self.assert_cancelled_and_told()

    def test_an_unreadable_e2e_proof_takes_the_car_off(self) -> None:
        with patch.object(DefaultOverlay, "mandatory_e2e_repo_slugs", side_effect=ValueError("scope unavailable")):
            assert release_armed_merge(URL) == ""

        self.assert_cancelled_and_told()

    def test_the_own_merge_pass_takes_the_car_off_and_judges_nothing_more(self) -> None:
        with patch("teatree.merge_gates.own_mr_merge.merges_as_the_owner", return_value=True):
            signal = judged_at_open_head(
                URL,
                ListedJudge(
                    "", lambda *_: pytest.fail("judged although the e2e gate holds its merge"), lambda *_: False
                ),
            )

        assert signal is not None
        assert "took its own car off the merge train" in signal.summary
        self.assert_cancelled_and_told()


class TestADirectCancelGoesOutOnlyForTheFactorysOwnCar(_ArmedMergeCase):
    def test_a_car_the_factory_joined_is_cancelled(self) -> None:
        self.factory_joined()
        self.ride(FACTORY_CAR)

        GitLabHTTPClient(token="owner-fixture").post_json(CANCEL_ROUTE, {})

        assert self.cancels() == 1

    def test_any_other_armed_merge_is_refused(self) -> None:
        cases = {
            "no join recorded": lambda: self.ride(FACTORY_CAR),
            "a person's car at the head the factory joined": lambda: (
                self.factory_joined(),
                self.ride(FACTORY_CAR + 1),
            ),
            "an auto-merge with no car": lambda: (self.factory_joined(), setattr(self.gitlab, "riding", False)),
            "an unreadable car": lambda: (self.ride(FACTORY_CAR), setattr(self.gitlab, "car_readable", False)),
            "a car answer that is no JSON": lambda: (
                self.factory_joined(),
                self.ride(FACTORY_CAR),
                setattr(self.gitlab, "car_readable", True),
                setattr(self.gitlab, "car_json", False),
            ),
        }
        for case, arrange in cases.items():
            with self.subTest(case=case):
                arrange()

                with pytest.raises(ForgeWriteRefusedError, match=NEVER_A_PERSONS):
                    GitLabHTTPClient(token="owner-fixture").post_json(CANCEL_ROUTE, {})

                assert self.gitlab.writes == []


class TestOnlyARepositoryTheGateCoversIsRead(_ArmedMergeCase):
    def test_a_request_elsewhere_is_never_read(self) -> None:
        assert release_armed_merge(f"https://gitlab.com/{BACKEND}/-/merge_requests/{PR_ID}") == ""

        assert self.gitlab.requests == []


class TestTheOwnMergePassReportsAHeldAutoMerge(_ArmedMergeCase):
    def test_the_pass_leaves_a_held_merge_with_no_recorded_join_armed_and_judges_nothing_more(self) -> None:
        for case, arrange in {"an auto-merge": lambda: None, "a train car": lambda: self.ride(FACTORY_CAR)}.items():
            with (
                self.subTest(case=case),
                patch("teatree.merge_gates.own_mr_merge.merges_as_the_owner", return_value=True),
            ):
                arrange()
                self.told.reset_mock()

                signal = judged_at_open_head(
                    URL,
                    ListedJudge(
                        "", lambda *_: pytest.fail("judged although the e2e gate holds its merge"), lambda *_: False
                    ),
                )

                assert signal is not None
                assert "the e2e gate holds its armed merge" in signal.summary
                self.assert_left_armed_and_told()

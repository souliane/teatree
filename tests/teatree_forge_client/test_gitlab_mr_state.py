import logging
from collections.abc import Callable
from typing import ClassVar
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.core.backend_protocols import DraftState
from teatree.core.gates.review_request_batch_gate import _OpenMergeRequests
from teatree.core.review.mr_ci_state import ci_state
from teatree.core.review.mr_triage import CiState
from teatree.forge_client.gitlab_mr_state import read_merge_request, with_head_pipeline
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.slack_broadcast_mr_classifier import ForgeMrStateClassifier
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from tests._outbound_wire import FORGE_HOST, URL_NOT_ON_THE_FORGE, tap_wire

_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_API = "https://gitlab.com/api/v4/projects/example-group%2Fexample-product/merge_requests/12"
_FAKE_CREDENTIAL = "not-a-real-credential"

type Seen = list[tuple[str, str]]


@pytest.fixture(autouse=True)
def no_glab_and_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    resolution = ForgeTokenResolution(
        credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
    )
    monkeypatch.setattr("teatree.forge_client.gitlab_mr_state.resolve_url_token", lambda *_, **__: resolution)


def _gitlab_answers(status: int, payload: RawAPIDict, seen: Seen) -> Callable[..., httpx.Response]:
    def get(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        seen.append((url, headers["PRIVATE-TOKEN"]))
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))

    return get


@pytest.mark.parametrize(
    ("status", "error_class"),
    [
        (401, ScannerErrorClass.AUTH),
        (403, ScannerErrorClass.AUTH),
        (429, ScannerErrorClass.RATE_LIMIT),
        (500, ScannerErrorClass.UNKNOWN),
    ],
)
def test_a_refused_read_is_a_classified_failure_never_a_merge_request(
    monkeypatch: pytest.MonkeyPatch, status: int, error_class: ScannerErrorClass
) -> None:
    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(status, {}, [])))

    with pytest.raises(ScannerError) as raised:
        read_merge_request(_MR, project="example-group/example-product", iid="12", token=_FAKE_CREDENTIAL)

    assert raised.value.error_class is error_class


_GREEN_MR = {"web_url": _MR, "sha": "a" * 40, "head_pipeline": {"sha": "a" * 40, "status": "success"}}


def test_a_listed_merge_request_gets_its_pipeline_from_the_single_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Seen = []
    monkeypatch.setattr(
        "teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(200, _GREEN_MR, seen))
    )

    listed = {"web_url": _MR, "title": "feat: something"}

    assert ci_state(listed) is CiState.UNKNOWN
    assert ci_state(with_head_pipeline(listed)) is CiState.GREEN
    assert seen == [(_API, _FAKE_CREDENTIAL)]


@pytest.mark.parametrize("already_listed", [False, True])
def test_an_old_green_pipeline_cannot_release_the_new_head(
    monkeypatch: pytest.MonkeyPatch, *, already_listed: bool
) -> None:
    head, old = "a" * 40, "b" * 40
    stale = {"status": "success", "sha": old}
    listed: RawAPIDict = {"web_url": _MR, "sha": head}
    if already_listed:
        listed["head_pipeline"] = stale
    detail = {"web_url": _MR, "sha": head, "head_pipeline": stale}
    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(200, detail, [])))
    assert ci_state(with_head_pipeline(listed)) is CiState.UNKNOWN


def test_a_null_listing_is_refreshed_when_the_current_pipeline_is_now_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = "a" * 40
    listed = {"web_url": _MR, "sha": head, "head_pipeline": None}
    detail = {**listed, "head_pipeline": {"status": "success", "sha": head}}
    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(200, detail, [])))
    assert ci_state(with_head_pipeline(listed)) is CiState.GREEN


class TestTheWorkGroupGateReadsCiFromTheMergeRequest(TestCase):
    def test_a_green_member_listed_without_its_pipeline_has_no_ci_blocker(self) -> None:
        listing = _OpenMergeRequests(
            overlay_name="t3-teatree", payload_by_url={_MR: {"web_url": _MR}}, groups={_MR: frozenset({_MR})}
        )
        green = _gitlab_answers(200, _GREEN_MR, [])

        with (
            patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(green)),
            patch("teatree.core.gates.review_request_batch_gate.draft_state", return_value=DraftState.NOT_DRAFT),
        ):
            readiness = listing._member_readiness(_MR)

        assert readiness.blockers == ()


_PROJECT_API = "https://gitlab.com/api/v4/projects/example-group%2Fexample-product"
_HEAD = "a" * 40
_CI_FILE_API = f"{_PROJECT_API}/repository/files/.gitlab-ci.yml?ref={_HEAD}"
_NO_PIPELINE = {"web_url": _MR, "sha": _HEAD, "head_pipeline": None, "source_project_id": 7, "target_project_id": 7}
_CI_SETTINGS = {"builds_access_level": "enabled", "ci_config_path": "", "auto_devops_enabled": False}
_NO_CI_FILE = {_API: (200, _NO_PIPELINE), _PROJECT_API: (200, _CI_SETTINGS), _CI_FILE_API: (404, {"message": "no"})}


def _routed(routes: dict[str, tuple[int, object]]) -> Callable[..., httpx.Response]:
    def get(url: str, **_: object) -> httpx.Response:
        status, payload = routes.get(url, (403, {"message": "unrouted"}))
        return httpx.Response(status, json=payload, request=httpx.Request("GET", url))

    return get


class TestAMemberWithNoPipelineAtItsHead(TestCase):
    """A repository with no CI never holds its group; one whose pipeline is not created yet waits for it."""

    CASES: ClassVar[dict[str, tuple[dict[str, tuple[int, object]], str]]] = {
        "no CI file at the head": (_NO_CI_FILE, ""),
        "CI switched off for the project": (
            {_API: (200, _NO_PIPELINE), _PROJECT_API: (200, {"builds_access_level": "disabled"})},
            "",
        ),
        "a CI file whose pipeline is not created yet": (
            {**_NO_CI_FILE, _CI_FILE_API: (200, {"file_name": ".gitlab-ci.yml"})},
            "ci_pending",
        ),
        "Auto DevOps runs a pipeline": (
            {**_NO_CI_FILE, _PROJECT_API: (200, {**_CI_SETTINGS, "auto_devops_enabled": True})},
            "ci_pending",
        ),
        "CI defined in another project": (
            {**_NO_CI_FILE, _PROJECT_API: (200, {**_CI_SETTINGS, "ci_config_path": "ci.yml@group/shared"})},
            "ci_pending",
        ),
        "settings that do not show the CI path": (
            {**_NO_CI_FILE, _PROJECT_API: (200, {"builds_access_level": "enabled"})},
            "ci_unknown",
        ),
        "unreadable settings": ({**_NO_CI_FILE, _PROJECT_API: (403, {})}, "ci_unknown"),
        "an unreadable CI file": ({**_NO_CI_FILE, _CI_FILE_API: (403, {})}, "ci_unknown"),
        "a merge request from a fork": (
            {**_NO_CI_FILE, _API: (200, {**_NO_PIPELINE, "source_project_id": 8})},
            "ci_unknown",
        ),
    }

    def test_each_answer_of_the_forge_gives_its_own_ci_blocker(self) -> None:
        for case, (routes, blocker) in self.CASES.items():
            listing = _OpenMergeRequests(
                overlay_name="t3-teatree",
                payload_by_url={_MR: {"web_url": _MR, "sha": _HEAD}},
                groups={_MR: frozenset({_MR})},
            )
            with (
                self.subTest(case=case),
                patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(_routed(routes))),
                patch("teatree.core.gates.review_request_batch_gate.draft_state", return_value=DraftState.NOT_DRAFT),
            ):
                readiness = listing._member_readiness(_MR)

                assert readiness.blockers == ((f"{_MR}: {blocker}",) if blocker else ())


class TestTheCoreClassifierSendsTheTokenOnlyToTheConfiguredForge(TestCase):
    def test_a_link_on_another_host_is_read_from_the_forge_and_never_sent_to_its_own_host(self) -> None:
        resolution = ForgeTokenResolution(
            credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
        )

        with (
            pytest.MonkeyPatch.context() as monkeypatch,
            patch("teatree.loop.scanners.slack_broadcast_mr_classifier.resolve_url_token", return_value=resolution),
        ):
            wire = tap_wire(monkeypatch)
            ForgeMrStateClassifier()([URL_NOT_ON_THE_FORGE])

        assert {request.url.host for request in wire} == {FORGE_HOST}


def test_a_listed_merge_request_not_on_the_forge_is_left_as_listed_with_no_token_and_no_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = tap_wire(monkeypatch)
    listed = {"web_url": URL_NOT_ON_THE_FORGE, "title": "feat: something"}
    resolution = ForgeTokenResolution(
        credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
    )

    with patch("teatree.forge_client.gitlab_mr_state.resolve_url_token", return_value=resolution) as resolved:
        assert with_head_pipeline(listed) == listed

    resolved.assert_not_called()
    assert wire == []


def test_the_skip_of_a_listed_merge_request_names_the_reason_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    tap_wire(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="teatree.forge_client.gitlab_mr_state"):
        with_head_pipeline({"web_url": URL_NOT_ON_THE_FORGE, "title": "feat: something"})

    [record] = caplog.records
    assert "host 'gitlab.com.other-host.example' is not 'gitlab.com'" in record.getMessage()
    assert record.exc_info is None


@pytest.mark.parametrize(
    "detail",
    [
        {"head_pipeline": {"status": "success"}},
        {"sha": "a" * 40},
        {"sha": "a" * 40, "head_pipeline": {"sha": "b" * 40, "status": "success"}},
        {"sha": "a" * 40, "head_pipeline": {}},
        {"head_pipeline": None},
    ],
)
def test_incomplete_or_stale_detail_supplies_no_pipeline_evidence(
    monkeypatch: pytest.MonkeyPatch, detail: RawAPIDict
) -> None:
    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(_gitlab_answers(200, detail, [])))
    assert "head_pipeline" not in with_head_pipeline({"web_url": _MR, "sha": "a" * 40})

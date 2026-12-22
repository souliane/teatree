from unittest.mock import MagicMock, patch

import httpx
from django.test import TestCase

from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import DraftState
from teatree.core.gates.review_request_batch_gate import _OpenMergeRequests
from teatree.core.overlay_loader import get_overlay
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.loop.domain_jobs import _ship_jobs_for_overlay
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.loop.scanners.my_prs_ci import MAX_READS_PER_TICK

_MR = "https://gitlab.com/example-group/example-product/-/merge_requests/12"
_FAKE_CREDENTIAL = "not-a-real-credential"
_TOKEN = ForgeTokenResolution(
    credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
)


def _green_single_read(url: str, **_: object) -> httpx.Response:
    payload = {"web_url": _MR, "sha": "a" * 40, "head_pipeline": {"sha": "a" * 40, "status": "success"}}
    return httpx.Response(200, json=payload, request=httpx.Request("GET", url))


def _blockers_of_a_listed_member() -> tuple[str, ...]:
    listing = _OpenMergeRequests(
        overlay_name="t3-teatree", payload_by_url={_MR: {"web_url": _MR}}, groups={_MR: frozenset({_MR})}
    )
    with (
        patch("teatree.utils.forge_http.ForgeSession.get", staticmethod(_green_single_read)),
        patch("teatree.forge_client.gitlab_mr_state.resolve_url_token", return_value=_TOKEN),
        patch("teatree.core.gates.review_request_batch_gate.draft_state", return_value=DraftState.NOT_DRAFT),
    ):
        return listing._member_readiness(_MR).blockers


def _shared_enricher_budget(overlay: str) -> int:
    backend = OverlayBackends(name=overlay, hosts=(MagicMock(),), identities=("the-owner",))
    scanners = [job.scanner for job in _ship_jobs_for_overlay(backend, all_backends=(backend,))]
    [reader] = [scanner for scanner in scanners if isinstance(scanner, MyPrsScanner)]
    return reader.ci_enricher.max_per_tick


class TestTheBatchGateReadsTheHeadPipelineOfAListedMergeRequest(TestCase):
    def test_a_green_member_listed_without_its_pipeline_has_no_blocker(self) -> None:
        assert _blockers_of_a_listed_member() == ()

    def test_core_leaves_the_listed_member_with_an_unknown_ci_when_no_overlay_reads_the_pipeline(self) -> None:
        with patch.object(get_overlay("t3-teatree"), "mr_ci", None):
            assert _blockers_of_a_listed_member() != ()


class TestEveryOpenMergeRequestGetsItsCiReadEachTick(TestCase):
    def test_the_overlay_sizes_the_budget_for_the_whole_open_listing(self) -> None:
        assert _shared_enricher_budget("t3-teatree") == 40

    def test_core_keeps_its_budget_when_the_overlay_names_none(self) -> None:
        with patch.object(get_overlay("t3-teatree"), "mr_ci", None):
            assert _shared_enricher_budget("t3-teatree") == MAX_READS_PER_TICK

    def test_core_keeps_its_budget_for_a_backend_no_overlay_is_registered_under(self) -> None:
        assert _shared_enricher_budget("an-overlay-nobody-registered") == MAX_READS_PER_TICK

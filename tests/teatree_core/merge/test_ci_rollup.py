"""Forge transport resolution and CI verdict classification for the keystone's live reads (BLUEPRINT §17.4.3).

``CodeHostQuery`` resolves the merge-transport backend for one PR/MR and routes the credential of the
slug's owner. A forge the factory has no transport for is refused loudly, never answered with an empty read.
"""

from unittest.mock import MagicMock, patch

import pytest

from teatree.core.backend_protocols import CHANGED_PATHS_UNAVAILABLE, ROLLUP_QUERY_FAILED, BackendResolutionError
from teatree.core.merge import CodeHostQuery
from teatree.core.merge.ci_rollup import attach_touched_paths
from teatree.core.merge.gitlab_pipeline import classify_gitlab_pipeline
from teatree.core.models import MergeClear
from teatree.core.overlay_loader import get_overlay
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.pr_ref import PrRef

_SLUG = "souliane/teatree"
_PR_ID = 2580
_SERVER = "https://gitlab.example.test/api/v4"
_REQUEST_PATH = f"{_SLUG}/-/merge_requests/{_PR_ID}"


class TestARequestIsReadOnlyOnTheServerConfiguredForItsCredential:
    @staticmethod
    def _query(
        url: str, provider: MagicMock, *, owner: str = FACTORY_OVERLAY, state: ForgeTokenState = ForgeTokenState.TOKEN
    ) -> None:
        token = "OWNER" if state is ForgeTokenState.TOKEN else ""
        resolution = ForgeTokenResolution("gitlab_token", owner, state, token=token)
        with (
            patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider),
            patch("teatree.core.merge.ci_rollup.resolve_slug_token", return_value=resolution),
            patch.object(get_overlay(FACTORY_OVERLAY).config, "gitlab_url", _SERVER),
        ):
            CodeHostQuery.for_ref(PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="gitlab"), url=url)

    def test_a_request_on_the_configured_server_is_read_there_with_its_credential(self) -> None:
        provider = MagicMock()
        self._query(f"https://gitlab.example.test/{_REQUEST_PATH}", provider)
        provider.build_gitlab_host.assert_called_once_with(token="OWNER", base_url=_SERVER)

    @pytest.mark.parametrize(
        "url",
        [
            f"https://gitlab.other.test/{_REQUEST_PATH}",
            f"https://someone@gitlab.example.test/{_REQUEST_PATH}",
            f"http://gitlab.example.test/{_REQUEST_PATH}",
        ],
        ids=["another-host", "user-info", "plain-http"],
    )
    def test_a_request_anywhere_else_is_not_read(self, url: str) -> None:
        provider = MagicMock()
        with pytest.raises(BackendResolutionError):
            self._query(url, provider)
        provider.build_gitlab_host.assert_not_called()

    @pytest.mark.parametrize("state", [ForgeTokenState.UNSET, ForgeTokenState.UNREADABLE])
    def test_a_request_its_owner_holds_no_credential_for_is_not_read(self, state: ForgeTokenState) -> None:
        provider = MagicMock()
        with pytest.raises(BackendResolutionError):
            self._query(f"https://gitlab.example.test/{_REQUEST_PATH}", provider, state=state)
        provider.build_gitlab_host.assert_not_called()

    def test_a_request_no_overlay_owns_is_not_read(self) -> None:
        provider = MagicMock()
        with pytest.raises(BackendResolutionError):
            self._query(f"https://gitlab.example.test/{_REQUEST_PATH}", provider, owner="")
        provider.build_gitlab_host.assert_not_called()


class TestCodeHostQueryCredentialRouting:
    @pytest.mark.parametrize(
        ("state", "expected"),
        [(ForgeTokenState.TOKEN, "OWNER"), (ForgeTokenState.UNSET, ""), (ForgeTokenState.UNREADABLE, "")],
    )
    def test_gitlab_query_uses_owner_token_or_existing_fallback(self, state: ForgeTokenState, expected: str) -> None:
        provider = MagicMock()
        resolution = ForgeTokenResolution(
            "gitlab_token", "owner", state, token="OWNER" if state is ForgeTokenState.TOKEN else ""
        )
        with (
            patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider),
            patch("teatree.core.merge.ci_rollup.resolve_slug_token", return_value=resolution) as resolve,
        ):
            CodeHostQuery.for_ref(PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="gitlab"))
        resolve.assert_called_once_with(_SLUG, forge="gitlab", credential="gitlab_token")
        provider.build_gitlab_host.assert_called_once_with(token=expected, base_url="")

    @pytest.mark.parametrize(
        ("rollup", "verdict"),
        [
            ([], "pending"),
            ([{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}], "green"),
            ([{"__typename": "StatusContext", "context": "deploy", "state": "EXPECTED"}], "pending"),
            ([{"__typename": "CheckRun", "name": "test", "status": "IN_PROGRESS", "conclusion": ""}], "pending"),
            (
                [
                    {
                        "__typename": "CheckRun",
                        "name": "test",
                        "status": "COMPLETED",
                        "conclusion": "FAILURE",
                        "startedAt": "1",
                    },
                    {
                        "__typename": "CheckRun",
                        "name": "test",
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "startedAt": "2",
                    },
                ],
                "green",
            ),
            ([{"__typename": "StatusContext", "context": "lint", "state": "ERROR"}], "failed"),
            ([ROLLUP_QUERY_FAILED], "unreadable"),
        ],
    )
    def test_a_github_pull_request_is_judged_on_its_required_checks_through_its_own_host(
        self, rollup: list[object], verdict: str
    ) -> None:
        host = MagicMock()
        host.fetch_required_checks_rollup.return_value = rollup
        with patch("teatree.core.merge.ci_rollup.code_host_for_url", return_value=host) as built:
            query = CodeHostQuery.for_ref(PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"))

        assert query.required_checks_status() == verdict
        built.assert_called_once_with(f"https://github.com/{_SLUG}")

    def test_a_github_repository_no_login_can_act_on_is_refused(self) -> None:
        with (
            patch("teatree.core.merge.ci_rollup.code_host_for_url", return_value=None),
            pytest.raises(BackendResolutionError, match="no GitHub login"),
        ):
            CodeHostQuery.for_ref(PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind="github"))

    @pytest.mark.parametrize("host_kind", ["bitbucket", ""])
    def test_a_forge_without_a_transport_is_refused_not_answered_with_an_empty_read(self, host_kind: str) -> None:
        provider = MagicMock()
        with (
            patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider),
            pytest.raises(BackendResolutionError, match="not a supported forge"),
        ):
            CodeHostQuery.for_ref(PrRef(slug=_SLUG, pr_id=_PR_ID, host_kind=host_kind))
        provider.build_gitlab_host.assert_not_called()


class _StubQuery:
    """A minimal stand-in for ``CodeHostQuery`` — only ``ref`` + ``pr_changed_paths``."""

    def __init__(self, paths: list[str], *, raises: bool = False) -> None:
        self.ref = PrRef(slug=_SLUG, pr_id=_PR_ID)
        self._paths = paths
        self._raises = raises

    def pr_changed_paths(self) -> list[str]:
        if self._raises:
            msg = "diff fetch boom"
            raise RuntimeError(msg)
        return self._paths


class TestAttachTouchedPaths:
    """``attach_touched_paths`` fails CLOSED to substrate on an unreadable/truncated diff."""

    def _logic_clear(self) -> MergeClear:
        return MergeClear(
            pr_id=_PR_ID,
            slug=_SLUG,
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

    def test_complete_paths_populate_touched_paths(self) -> None:
        clear = self._logic_clear()
        attach_touched_paths(clear, _StubQuery(["a.py", "b.py"]))
        assert clear.touched_paths == ("a.py", "b.py")
        assert clear.substrate_paths_indeterminate is False
        assert clear.is_substrate() is False

    def test_unavailable_sentinel_holds_as_substrate(self) -> None:
        clear = self._logic_clear()
        attach_touched_paths(clear, _StubQuery([CHANGED_PATHS_UNAVAILABLE]))
        assert clear.substrate_paths_indeterminate is True
        assert clear.is_substrate() is True

    def test_fetch_exception_holds_as_substrate(self) -> None:
        clear = self._logic_clear()
        attach_touched_paths(clear, _StubQuery([], raises=True))
        assert clear.substrate_paths_indeterminate is True
        assert clear.is_substrate() is True

    def test_empty_path_list_holds_as_substrate(self) -> None:
        # A real open PR always changes >=1 file, so `[]` is a failed read rather than a
        # confirmed non-substrate diff — the rule ``pr_diff_is_substrate`` already applies.
        clear = self._logic_clear()
        attach_touched_paths(clear, _StubQuery([]))
        assert clear.substrate_paths_indeterminate is True
        assert clear.is_substrate() is True


class TestGitlabPipelineClassification:
    """F2.1: ONLY ``success`` is green; ``manual`` is pending and ``skipped`` is its own class (not-passed CI)."""

    def test_success_is_green(self) -> None:
        assert classify_gitlab_pipeline("success") == "green"

    def test_manual_is_pending_not_green(self) -> None:
        # A blocked-manual pipeline has NOT run its later required stages — it must
        # never merge a keystone MR as "all checks passed".
        assert classify_gitlab_pipeline("manual") == "pending"

    def test_skipped_is_its_own_terminal_class_never_green_never_pending(self) -> None:
        assert classify_gitlab_pipeline("skipped") == "skipped"

    def test_running_is_pending(self) -> None:
        assert classify_gitlab_pipeline("running") == "pending"

    def test_failed_is_failed(self) -> None:
        assert classify_gitlab_pipeline("failed") == "failed"

    def test_canceled_is_failed(self) -> None:
        assert classify_gitlab_pipeline("canceled") == "failed"

    def test_case_insensitive_manual_is_pending(self) -> None:
        # The classifier lower-cases first, so a MANUAL/Manual status is still pending.
        assert classify_gitlab_pipeline("MANUAL") == "pending"
        assert classify_gitlab_pipeline("Skipped") == "skipped"

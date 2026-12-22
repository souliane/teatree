"""GitLab §17.4.3 merge RPC over httpx — fail-closed reads + byte-for-byte merge parity.

The whole surface used to shell out to the ``glab`` BINARY, which the deploy image
never installs, so every call raised ``FileNotFoundError`` there. These tests pin
the httpx port: every read still degrades to its fail-closed sentinel on any forge
failure, and ``merge_pr_squash_bound`` still renders a failure into the
``(returncode, stdout, stderr)`` triple that ``core.merge.merge_response``
classifies — asserted by running the REAL classifier, not by matching strings.
"""

import datetime as dt
import json
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.gitlab import merge_rpc
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc
from teatree.core.backend_protocols import (
    CHANGED_PATHS_UNAVAILABLE,
    HEAD_SHA_UNREADABLE,
    BackendResolutionError,
    CodeHostBackend,
    ForgeMergeResult,
    MergeConflictState,
    PrMessage,
    changed_paths_unavailable,
    rollup_query_failed,
)
from teatree.core.evidence.forge_content import CarrierMerge, ContentVerdictKind, PrCarriers, classify_content
from teatree.core.merge.errors import MergeHeadMovedError, MergePreconditionError, MergeTransientError
from teatree.core.merge.merge_response import _raise_bound_merge_failure

_SLUG = "acme/widget"
_ENCODED = "acme%2Fwidget"
_IID = 104
_SHA = "a" * 40
_MESSAGE = PrMessage(title="Tidy the widget", body="Tidies the widget.")


@dataclass(frozen=True)
class _MrScript:
    """The merge request's scripted reads (each GET pops one, the last repeats) and its update response."""

    reads: list[object]
    put: httpx.Response | None = None


class _FakeClient:
    """A ``GitLabAPI`` stand-in: scripted payloads per endpoint, recorded calls."""

    def __init__(
        self,
        *,
        get: object = None,
        paginated: list[dict[str, object]] | None = None,
        put: httpx.Response | None = None,
        raises: Exception | None = None,
        mr: "_MrScript | None" = None,
    ) -> None:
        self._get = get
        self._paginated = paginated or []
        self._put = put
        self._raises = raises
        self._mr_reads = list(mr.reads) if mr else []
        self._mr_put = mr.put if mr else None
        self.get_calls: list[str] = []
        self.paginated_calls: list[str] = []
        self.put_calls: list[tuple[str, dict[str, object], bool]] = []

    def get_json(self, endpoint: str) -> object:
        self.get_calls.append(endpoint)
        if self._raises is not None:
            raise self._raises
        if self._mr_reads and endpoint == f"projects/{_ENCODED}/merge_requests/{_IID}":
            read = self._mr_reads.pop(0) if len(self._mr_reads) > 1 else self._mr_reads[0]
            if isinstance(read, Exception):
                raise read
            return read
        return self._get

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        del require_list
        self.paginated_calls.append(endpoint)
        if self._raises is not None:
            raise self._raises
        return self._paginated

    def put_response(
        self,
        endpoint: str,
        payload: dict[str, object] | None = None,
        *,
        idempotent: bool = True,
    ) -> httpx.Response:
        self.put_calls.append((endpoint, payload or {}, idempotent))
        if self._raises is not None:
            raise self._raises
        if self._mr_put is not None and not endpoint.endswith("/merge"):
            return self._mr_put
        assert self._put is not None
        return self._put


class _TrainClient(_FakeClient):
    """A project that merges through its merge train: the train answers the POST that joins it."""

    def __init__(self, post: httpx.Response, *, title: str = "Tidy the widget") -> None:
        super().__init__(
            get={"merge_trains_enabled": True}, mr=_MrScript([{"title": title, "description": "Tidies the widget."}])
        )
        self._post = post
        self.post_calls: list[tuple[str, dict[str, object]]] = []

    def post_response(self, endpoint: str, payload: dict[str, object] | None = None) -> httpx.Response:
        self.post_calls.append((endpoint, payload or {}))
        return self._post


def _response(status: int, body: str) -> httpx.Response:
    return httpx.Response(status, text=body, request=httpx.Request("PUT", "https://gitlab.example/api"))


def _rpc(**kwargs: object) -> GitLabApiMergeRpc:
    return GitLabApiMergeRpc(_FakeClient(**kwargs))


# Every way the transport can fail to answer: HTTP status, transport-level, missing
# credential, unparsable body. Each must degrade to the method's fail-closed sentinel.
_READ_FAILURES = [
    httpx.HTTPStatusError("404", request=httpx.Request("GET", "https://x"), response=httpx.Response(404)),
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("slow"),
    BackendResolutionError("no token"),
    json.JSONDecodeError("bad", "{", 0),
]


class TestNoBinaryDependency:
    @pytest.mark.parametrize("primitive", ["shutil", "subprocess", "utils.run", "run_allowed_to_fail"])
    def test_module_shells_out_to_nothing(self, primitive: str) -> None:
        # The whole point: the deploy image ships no `glab`, so any
        # subprocess primitive here would re-strand the merge surface.
        assert primitive not in Path(merge_rpc.__file__).read_text(encoding="utf-8")


class TestFetchLiveHeadSha:
    def test_reads_the_encoded_project_mr_endpoint(self) -> None:
        client = _FakeClient(get={"sha": _SHA})
        assert GitLabApiMergeRpc(client).fetch_live_head_sha(slug=_SLUG, pr_id=_IID) == _SHA
        assert client.get_calls == [f"projects/{_ENCODED}/merge_requests/{_IID}"]

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_unreadable_sentinel_on_any_forge_failure(self, failure: Exception) -> None:
        # NOT ``""``: a read that failed and an MR carrying no sha are different
        # facts, and a caller handed the same value for both reports a head that
        # moved when in truth nobody could look.
        assert _rpc(raises=failure).fetch_live_head_sha(slug=_SLUG, pr_id=_IID) == HEAD_SHA_UNREADABLE

    def test_unreadable_sentinel_on_non_object_payload(self) -> None:
        assert _rpc(get=[1, 2]).fetch_live_head_sha(slug=_SLUG, pr_id=_IID) == HEAD_SHA_UNREADABLE

    def test_a_readable_mr_carrying_no_sha_is_still_empty(self) -> None:
        # The forge DID answer here, just degradedly — that is not an unreadable read.
        assert _rpc(get={"iid": _IID}).fetch_live_head_sha(slug=_SLUG, pr_id=_IID) == ""


class TestFetchPrMergeState:
    def test_merged_state_is_upper_cased(self) -> None:
        state = _rpc(get={"state": "merged", "merge_commit_sha": "deadbeef"}).fetch_pr_merge_state(
            slug=_SLUG, pr_id=_IID
        )
        assert (state.state, state.merge_commit_oid) == ("MERGED", "deadbeef")
        assert state.is_merged

    def test_squash_commit_sha_is_the_fallback_oid(self) -> None:
        state = _rpc(get={"state": "merged", "squash_commit_sha": "squashed"}).fetch_pr_merge_state(
            slug=_SLUG, pr_id=_IID
        )
        assert state.merge_commit_oid == "squashed"
        assert state.raw_merge_commit_oid == ""

    def test_both_merge_shas_remain_available_to_verify_recorded_evidence(self) -> None:
        state = _rpc(
            get={"state": "merged", "merge_commit_sha": "merged", "squash_commit_sha": "squashed"}
        ).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.merge_commit_oid == "merged"
        assert state.raw_merge_commit_oid == "merged"
        assert state.squash_commit_oid == "squashed"

    def test_merged_fast_forward_uses_mr_head_sha(self) -> None:
        state = _rpc(
            get={"state": "merged", "merge_commit_sha": None, "squash_commit_sha": None, "sha": _SHA}
        ).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.is_merged
        assert state.merge_commit_oid == _SHA
        assert state.raw_merge_commit_oid == ""

    def test_open_mr_head_is_not_merge_evidence(self) -> None:
        state = _rpc(get={"state": "opened", "sha": _SHA}).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.merge_commit_oid == ""

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_empty_state_on_any_forge_failure(self, failure: Exception) -> None:
        state = _rpc(raises=failure).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert (state.state, state.merge_commit_oid) == ("", "")
        assert not state.is_merged


class TestFetchPrMergeStateConflictAxis:
    """The conflict axis must be READ, not left at its ``UNKNOWN`` default.

    The httpx transport must call the conflict mapper, or every GitLab MR reports ``UNKNOWN``.
    ``mr_conflict`` turns any non-``CLEAN`` verdict into a signal, which manufactured one permanent
    "merge state unreadable" signal per open MR — indistinguishable from the genuine "the forge is
    still computing it" case the tri-state exists to report.
    """

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({"has_conflicts": False, "detailed_merge_status": "mergeable"}, MergeConflictState.CLEAN),
            ({"has_conflicts": True, "detailed_merge_status": "conflict"}, MergeConflictState.CONFLICTED),
            # `has_conflicts` is authoritative on its own — a draft / unapproved MR still
            # reports its real conflict state instead of hiding behind the detailed status.
            ({"has_conflicts": True, "detailed_merge_status": "checking"}, MergeConflictState.CONFLICTED),
            ({"detailed_merge_status": "conflict"}, MergeConflictState.CONFLICTED),
            # Still computing: `has_conflicts` is a default here, not a finding.
            ({"has_conflicts": False, "detailed_merge_status": "checking"}, MergeConflictState.UNKNOWN),
            ({"has_conflicts": False, "detailed_merge_status": "unchecked"}, MergeConflictState.UNKNOWN),
            ({"has_conflicts": False, "detailed_merge_status": "preparing"}, MergeConflictState.UNKNOWN),
            ({"has_conflicts": False}, MergeConflictState.UNKNOWN),
            ({}, MergeConflictState.UNKNOWN),
            ({"has_conflicts": False, "detailed_merge_status": "not_approved"}, MergeConflictState.CLEAN),
            ({"has_conflicts": False, "detailed_merge_status": "draft_status"}, MergeConflictState.CLEAN),
            ({"has_conflicts": False, "detailed_merge_status": "ci_still_running"}, MergeConflictState.CLEAN),
            ({"has_conflicts": False, "detailed_merge_status": "discussions_not_resolved"}, MergeConflictState.CLEAN),
        ],
    )
    def test_maps_the_gitlab_pair_onto_the_conflict_axis(
        self, payload: dict[str, object], expected: MergeConflictState
    ) -> None:
        state = _rpc(get={"state": "opened", **payload}).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.conflict is expected

    def test_a_mergeable_mr_is_clean_so_the_scanner_stays_silent(self) -> None:
        """The regression itself: a healthy open MR must produce NO conflict signal."""
        rpc = _rpc(get={"state": "opened", "has_conflicts": False, "detailed_merge_status": "mergeable"})
        assert rpc.fetch_pr_merge_state(slug=_SLUG, pr_id=_IID).conflict is MergeConflictState.CLEAN

    def test_an_unreadable_mr_stays_unknown(self) -> None:
        state = _rpc(raises=httpx.ConnectError("refused")).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.conflict is MergeConflictState.UNKNOWN


class TestFetchPrAuthor:
    def test_merge_state_carries_actor_and_time(self) -> None:
        mr = {
            "state": "merged",
            "merge_commit_sha": _SHA,
            "merge_user": {"username": "operator"},
            "merged_at": "2026-10-25T12:00:00Z",
        }
        state = _rpc(get=mr).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert (state.merged_by, state.merged_at) == ("operator", "2026-10-25T12:00:00Z")

    def test_merge_state_falls_back_to_merged_by(self) -> None:
        state = _rpc(get={"state": "merged", "merged_by": {"username": "backup"}}).fetch_pr_merge_state(
            slug=_SLUG, pr_id=_IID
        )
        assert (state.merged_by, state.merged_at) == ("backup", "")

    def test_merge_state_falls_back_when_merge_user_has_no_username(self) -> None:
        state = _rpc(
            get={"state": "merged", "merge_user": {"id": 1}, "merged_by": {"username": "backup"}}
        ).fetch_pr_merge_state(slug=_SLUG, pr_id=_IID)
        assert state.merged_by == "backup"

    def test_merge_state_null_actor_and_time_are_empty(self) -> None:
        state = _rpc(get={"state": "merged", "merge_user": None, "merged_at": None}).fetch_pr_merge_state(
            slug=_SLUG, pr_id=_IID
        )
        assert (state.merged_by, state.merged_at) == ("", "")

    def test_non_string_actor_is_not_recorded_as_a_login(self) -> None:
        state = _rpc(get={"state": "merged", "merge_user": {"username": 42}}).fetch_pr_merge_state(
            slug=_SLUG, pr_id=_IID
        )
        assert state.merged_by == ""

    def test_username(self) -> None:
        assert _rpc(get={"author": {"username": "souliane"}}).fetch_pr_author(slug=_SLUG, pr_id=_IID) == "souliane"

    def test_empty_when_author_is_not_an_object(self) -> None:
        assert _rpc(get={"author": "souliane"}).fetch_pr_author(slug=_SLUG, pr_id=_IID) == ""

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_empty_on_any_forge_failure(self, failure: Exception) -> None:
        assert _rpc(raises=failure).fetch_pr_author(slug=_SLUG, pr_id=_IID) == ""


class TestFetchPrOwnershipFacts:
    def test_the_author_labels_and_source_branch_the_forge_reports(self) -> None:
        facts = _rpc(
            get={"author": {"username": "bot"}, "labels": ["factory::kube-box"], "source_branch": "fix/x", "title": "x"}
        )

        assert facts.fetch_pr_ownership_facts(slug=_SLUG, pr_id=_IID) == {
            "author": {"username": "bot"},
            "labels": ["factory::kube-box"],
            "source_branch": "fix/x",
        }

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_empty_on_any_forge_failure_which_owns_nothing(self, failure: Exception) -> None:
        assert _rpc(raises=failure).fetch_pr_ownership_facts(slug=_SLUG, pr_id=_IID) == {}


class TestFetchPrLastPush:
    def test_the_time_the_current_head_was_pushed_whatever_moved_the_request_since(self) -> None:
        versions = [
            {"head_commit_sha": _SHA, "created_at": "2026-11-02T09:00:00+00:00"},
            {"head_commit_sha": "0" * 40, "created_at": "2026-11-20T09:00:00+00:00"},
        ]
        rpc = _rpc(get=versions, mr=_MrScript([{"sha": _SHA, "updated_at": "2026-12-01T00:00:00+00:00"}]))

        pushed = rpc.fetch_pr_last_push(slug=_SLUG, pr_id=_IID)

        assert pushed == dt.datetime(2026, 11, 2, 9, tzinfo=dt.UTC)

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_unknown_on_any_forge_failure(self, failure: Exception) -> None:
        assert _rpc(raises=failure).fetch_pr_last_push(slug=_SLUG, pr_id=_IID) is None


class TestFetchPrSameRepo:
    def test_same_project_ids_are_same_repo(self) -> None:
        assert _rpc(get={"source_project_id": 7, "target_project_id": 7}).fetch_pr_same_repo(slug=_SLUG, pr_id=_IID)

    def test_distinct_project_ids_are_a_fork(self) -> None:
        assert (
            _rpc(get={"source_project_id": 9, "target_project_id": 7}).fetch_pr_same_repo(slug=_SLUG, pr_id=_IID)
            is False
        )

    def test_indeterminate_when_ids_are_not_integers(self) -> None:
        assert _rpc(get={"iid": _IID}).fetch_pr_same_repo(slug=_SLUG, pr_id=_IID) is None

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_indeterminate_on_any_forge_failure(self, failure: Exception) -> None:
        assert _rpc(raises=failure).fetch_pr_same_repo(slug=_SLUG, pr_id=_IID) is None


class TestFetchPrMessage:
    def test_title_and_description(self) -> None:
        mr = {"title": "Tidy the widget", "description": "Tidies it."}
        assert _rpc(get=mr).fetch_pr_message(slug=_SLUG, pr_id=_IID) == PrMessage("Tidy the widget", "Tidies it.")

    def test_a_null_description_is_an_empty_body(self) -> None:
        mr = {"title": "Tidy the widget", "description": None}
        assert _rpc(get=mr).fetch_pr_message(slug=_SLUG, pr_id=_IID) == PrMessage("Tidy the widget", "")

    def test_the_address_the_forge_names_travels_with_the_message(self) -> None:
        mr = {
            "title": "Tidy the widget",
            "description": "",
            "web_url": "https://gitlab.example.com/g/p/-/merge_requests/3",
        }
        assert _rpc(get=mr).fetch_pr_message(slug=_SLUG, pr_id=_IID) == PrMessage(
            "Tidy the widget", "", "https://gitlab.example.com/g/p/-/merge_requests/3"
        )

    @pytest.mark.parametrize(
        "mr",
        [{"description": "x"}, {"title": " ", "description": "x"}, {"title": "t", "description": 7}, ["not", "an mr"]],
    )
    def test_unreadable_without_a_title_and_a_text_body(self, mr: object) -> None:
        assert _rpc(get=mr).fetch_pr_message(slug=_SLUG, pr_id=_IID) is None

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_unreadable_on_any_forge_failure(self, failure: Exception) -> None:
        assert _rpc(raises=failure).fetch_pr_message(slug=_SLUG, pr_id=_IID) is None


class TestFetchRequiredChecks:
    def test_reads_the_mr_pipelines_endpoint(self) -> None:
        client = _FakeClient(get=[{"id": 1, "status": "success"}])
        rollup = GitLabApiMergeRpc(client).fetch_required_checks_rollup(slug=_SLUG, pr_id=_IID)
        assert rollup == [{"id": 1, "status": "success"}]
        assert client.get_calls == [f"projects/{_ENCODED}/merge_requests/{_IID}/pipelines"]

    def test_a_non_object_entry_leaves_the_rollup_unreadable(self) -> None:
        assert rollup_query_failed(_rpc(get=["junk", {"id": 1}]).fetch_required_checks_rollup(slug=_SLUG, pr_id=_IID))

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_sentinel_on_any_forge_failure(self, failure: Exception) -> None:
        assert rollup_query_failed(_rpc(raises=failure).fetch_required_checks_rollup(slug=_SLUG, pr_id=_IID))

    def test_sentinel_on_non_list_payload(self) -> None:
        assert rollup_query_failed(_rpc(get={"status": "success"}).fetch_required_checks_rollup(slug=_SLUG, pr_id=_IID))


class TestFetchPrChangedPaths:
    def test_a_rename_lists_both_its_paths(self) -> None:
        client = _FakeClient(
            paginated=[
                {"new_path": "tests/production.py", "old_path": "production.py"},
                {"new_path": "a.py", "old_path": "a.py"},
                {"new_path": "b.py"},
            ]
        )
        paths = GitLabApiMergeRpc(client).fetch_pr_changed_paths(slug=_SLUG, pr_id=_IID)
        assert paths == ["tests/production.py", "production.py", "a.py", "b.py"]
        assert client.paginated_calls == [f"projects/{_ENCODED}/merge_requests/{_IID}/diffs?per_page=100"]

    @pytest.mark.parametrize(
        ("second_page", "cursor"),
        [({"message": "500 Internal Server Error"}, "2"), ([{"new_path": "src/app.py"}], "not-a-page")],
    )
    def test_a_walk_that_cannot_finish_is_unavailable(self, second_page: object, cursor: str) -> None:
        api = GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")

        def get(url: str, **_: object) -> httpx.Response:
            request = httpx.Request("GET", url)
            if "page=2" in url:
                return httpx.Response(200, json=second_page, headers={"x-next-page": ""}, request=request)
            return httpx.Response(
                200, json=[{"new_path": "tests/test_a.py"}], headers={"x-next-page": cursor}, request=request
            )

        with patch("httpx.Client.get", side_effect=get):
            paths = GitLabApiMergeRpc(api).fetch_pr_changed_paths(slug=_SLUG, pr_id=_IID)

        assert paths == [CHANGED_PATHS_UNAVAILABLE]

    @pytest.mark.parametrize("incomplete", [{"new_path": None, "old_path": None}, {"old_path": "b.py"}])
    def test_an_incomplete_entry_makes_the_diff_unavailable(self, incomplete: dict[str, str | None]) -> None:
        paths = _rpc(paginated=[incomplete, {"new_path": "a.py"}]).fetch_pr_changed_paths(slug=_SLUG, pr_id=_IID)
        assert paths == [CHANGED_PATHS_UNAVAILABLE]

    @pytest.mark.parametrize("failure", _READ_FAILURES)
    def test_sentinel_on_any_forge_failure(self, failure: Exception) -> None:
        paths = _rpc(raises=failure).fetch_pr_changed_paths(slug=_SLUG, pr_id=_IID)
        assert changed_paths_unavailable(paths)
        assert paths == [CHANGED_PATHS_UNAVAILABLE]


def _classify(result: object) -> None:
    """Run the REAL core classifier over a merge result — the parity contract itself."""
    _raise_bound_merge_failure(
        result=result,
        slug=_SLUG,
        pr_id=_IID,
        expected_head_oid=_SHA,
    )


class TestMergePrSquashBound:
    def test_success_binds_the_sha_and_squashes_non_idempotently(self) -> None:
        client = _FakeClient(put=_response(200, json.dumps({"merge_commit_sha": "landed"})))
        result = GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert (result.returncode, result.merged_sha) == (0, "landed")
        endpoint, payload, idempotent = client.put_calls[0]
        assert endpoint == f"projects/{_ENCODED}/merge_requests/{_IID}/merge"
        assert payload == {
            "sha": _SHA,
            "squash": True,
            "squash_commit_message": "Tidy the widget",
            "merge_commit_message": "Tidy the widget\n\nTidies the widget.",
        }
        # A blind transport replay of a merge that already LANDED would 405 and brick
        # the keystone; core reconciles then retries, so the transport must not.
        assert idempotent is False

    def test_no_squash_asks_for_a_merge_commit(self) -> None:
        client = _FakeClient(get={"merge_method": "merge"}, put=_response(200, json.dumps({"merge_commit_sha": "l"})))
        GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE, squash=False
        )
        assert client.put_calls[0][1] == {
            "sha": _SHA,
            "squash": False,
            "merge_commit_message": "Tidy the widget\n\nTidies the widget.",
        }

    @pytest.mark.parametrize("project", [{"merge_method": "ff"}, {}, None])
    def test_no_squash_refuses_a_project_that_would_not_land_a_merge_commit(self, project: object) -> None:
        client = _FakeClient(get=project, put=_response(200, json.dumps({"merge_commit_sha": "l"})))
        result = GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE, squash=False
        )
        assert result.returncode == 1
        assert "merge commit" in result.stderr
        assert client.put_calls == []

    def test_sha_is_the_fallback_merged_oid(self) -> None:
        result = _rpc(put=_response(200, json.dumps({"sha": "landed"}))).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert result.merged_sha == "landed"

    def test_unparseable_success_body_leaves_the_merged_sha_empty(self) -> None:
        result = _rpc(put=_response(200, "{not json")).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert (result.returncode, result.merged_sha) == (0, "")

    def test_sha_mismatch_409_classifies_head_moved(self) -> None:
        result = _rpc(
            put=_response(409, json.dumps({"message": "SHA does not match HEAD of source branch"}))
        ).merge_pr_squash_bound(slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE)
        assert result.returncode != 0
        with pytest.raises(MergeHeadMovedError, match="head moved off"):
            _classify(result)

    @pytest.mark.parametrize("status", [405, 422])
    def test_policy_refusal_is_never_retried(self, status: int) -> None:
        result = _rpc(put=_response(status, json.dumps({"message": "Method Not Allowed"}))).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        with pytest.raises(MergePreconditionError):
            _classify(result)

    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_gateway_failures_classify_transient(self, status: int) -> None:
        result = _rpc(put=_response(status, "")).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        with pytest.raises(MergeTransientError):
            _classify(result)

    @pytest.mark.parametrize(
        "failure",
        [
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("slow"),
            httpx.RemoteProtocolError("server disconnected"),
            httpx.ProxyError("bad proxy"),
        ],
    )
    def test_every_transport_failure_classifies_transient(self, failure: Exception) -> None:
        # The forge issued NO verdict, so the merge is retryable — core re-probes
        # `_already_merged_at` before each retry, which is what makes this safe.
        result = _rpc(raises=failure).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert result.returncode != 0
        with pytest.raises(MergeTransientError):
            _classify(result)

    def test_missing_credential_is_a_refusal_not_a_retry(self) -> None:
        # A credential outage is not momentary — retrying it three times only
        # delays the loud failure the operator has to fix.
        result = _rpc(raises=BackendResolutionError("no token")).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        with pytest.raises(MergePreconditionError):
            _classify(result)


class TestAMergeTrainProjectJoinsItsTrainInsteadOfMerging:
    def test_the_head_joins_the_train_bound_to_its_sha_and_nothing_merges(self) -> None:
        client = _TrainClient(_response(201, json.dumps([{"id": 1}])))
        result = GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert (result.returncode, result.merged_sha, result.joined_merge_train) == (0, "", True)
        assert client.post_calls == [
            (
                f"projects/{_ENCODED}/merge_trains/merge_requests/{_IID}",
                {"sha": _SHA, "squash": True, "auto_merge": True},
            )
        ]
        assert client.put_calls == []

    def test_a_title_edited_after_the_scan_is_refused_before_the_train_is_asked(self) -> None:
        client = _TrainClient(_response(201, "[]"), title="Tidy the widget, then something else")
        result = GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert result.returncode == 1
        assert "changed after the merge-message scan" in result.stderr
        assert client.post_calls == []
        with pytest.raises(MergePreconditionError):
            _classify(result)

    def test_a_moved_head_is_refused_as_on_a_direct_merge(self) -> None:
        moved = _response(409, json.dumps({"message": "SHA does not match HEAD of source branch"}))
        result = GitLabApiMergeRpc(_TrainClient(moved)).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert not result.joined_merge_train
        with pytest.raises(MergeHeadMovedError, match="head moved off"):
            _classify(result)


_MR_ENDPOINT = f"projects/{_ENCODED}/merge_requests/{_IID}"
_SQUASHING = {"squash": True, "squash_on_merge": True}
_NOT_SQUASHING = {"squash": False, "squash_on_merge": False}


def _no_squash_merge(client: _FakeClient) -> ForgeMergeResult:
    return GitLabApiMergeRpc(client).merge_pr_squash_bound(
        slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE, squash=False
    )


class TestNoSquashHonoursTheMergeRequestsOwnSquashFlag:
    """GitLab squashes on merge when the MR's own ``squash`` flag is on, whatever the merge call's ``squash`` says.

    A project with ``squash_option = default_on`` creates every MR with that flag on, so a ``--no-squash`` merge
    that only sent ``squash: false`` on the merge call landed a squash commit anyway (probed on GitLab.com).
    """

    def test_a_squashing_merge_request_is_set_to_not_squash_before_the_merge(self) -> None:
        client = _FakeClient(
            get={"merge_method": "merge", "squash_option": "default_on"},
            mr=_MrScript([_SQUASHING, _NOT_SQUASHING], _response(200, json.dumps(_NOT_SQUASHING))),
            put=_response(200, json.dumps({"merge_commit_sha": "landed", "squash_commit_sha": None})),
        )
        result = _no_squash_merge(client)
        assert (result.returncode, result.merged_sha) == (0, "landed")
        assert [(endpoint, payload.get("squash")) for endpoint, payload, _ in client.put_calls] == [
            (_MR_ENDPOINT, False),
            (f"{_MR_ENDPOINT}/merge", False),
        ]
        assert client.put_calls[0][1] == {"squash": False}

    def test_a_merge_request_that_does_not_squash_is_not_written_to(self) -> None:
        client = _FakeClient(
            get={"merge_method": "merge"},
            mr=_MrScript([_NOT_SQUASHING]),
            put=_response(200, json.dumps({"merge_commit_sha": "landed"})),
        )
        assert _no_squash_merge(client).returncode == 0
        assert [endpoint for endpoint, _, _ in client.put_calls] == [f"{_MR_ENDPOINT}/merge"]

    def test_the_default_squash_merge_never_touches_the_merge_request_flag(self) -> None:
        client = _FakeClient(
            mr=_MrScript([_SQUASHING], _response(200, "{}")),
            put=_response(200, json.dumps({"merge_commit_sha": "landed"})),
        )
        GitLabApiMergeRpc(client).merge_pr_squash_bound(
            slug=_SLUG, pr_id=_IID, expected_head_oid=_SHA, message=_MESSAGE
        )
        assert [endpoint for endpoint, _, _ in client.put_calls] == [f"{_MR_ENDPOINT}/merge"]

    def test_a_forge_that_keeps_squashing_is_refused_before_anything_merges(self) -> None:
        still_squashing = {"squash": False, "squash_on_merge": True}
        client = _FakeClient(
            get={"merge_method": "merge", "squash_option": "always"},
            mr=_MrScript([_SQUASHING, still_squashing], _response(200, json.dumps(still_squashing))),
            put=_response(200, json.dumps({"merge_commit_sha": "landed"})),
        )
        result = _no_squash_merge(client)
        assert result.returncode == 1
        assert "always" in result.stderr
        assert "squash" in result.stderr
        assert [endpoint for endpoint, _, _ in client.put_calls] == [_MR_ENDPOINT]
        with pytest.raises(MergePreconditionError, match="always"):
            _classify(result)

    def test_an_unreadable_merge_request_is_retried_not_merged_squashed(self) -> None:
        client = _FakeClient(
            get={"merge_method": "merge"},
            mr=_MrScript([httpx.ConnectError("refused")]),
            put=_response(200, json.dumps({"merge_commit_sha": "landed"})),
        )
        result = _no_squash_merge(client)
        assert result.returncode == 1
        assert client.put_calls == []
        with pytest.raises(MergeTransientError):
            _classify(result)

    def test_a_refused_flag_update_stops_the_merge_with_the_forge_reason(self) -> None:
        client = _FakeClient(
            get={"merge_method": "merge"},
            mr=_MrScript([_SQUASHING], _response(403, json.dumps({"message": "403 Forbidden"}))),
            put=_response(200, json.dumps({"merge_commit_sha": "landed"})),
        )
        result = _no_squash_merge(client)
        assert result.returncode == 1
        assert "403" in result.stderr
        assert [endpoint for endpoint, _, _ in client.put_calls] == [_MR_ENDPOINT]

    def test_a_no_squash_merge_the_forge_squashed_anyway_is_reported_loudly(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _FakeClient(
            get={"merge_method": "merge"},
            mr=_MrScript([_NOT_SQUASHING]),
            put=_response(200, json.dumps({"merge_commit_sha": "landed", "squash_commit_sha": "b" * 40})),
        )
        with caplog.at_level("ERROR", logger=merge_rpc.logger.name):
            result = _no_squash_merge(client)
        # The merge already landed: it stays a success so the consumed CLEAR and the ticket state follow it.
        assert (result.returncode, result.merged_sha) == (0, "landed")
        assert "squashed" in result.stderr
        assert "b" * 10 in result.stderr
        assert any(record.levelname == "ERROR" and "squashed" in record.getMessage() for record in caplog.records)


class TestFetchPrContentSnapshot:
    def test_fails_closed_naming_the_merge_request_and_reads_nothing(self) -> None:
        client = _FakeClient()

        snapshot = GitLabApiMergeRpc(client).fetch_pr_content_snapshot(slug=_SLUG, pr_id=_IID)

        assert classify_content(snapshot).kind is ContentVerdictKind.UNKNOWN
        assert f"{_SLUG}!{_IID}" in snapshot.unreadable
        assert (client.get_calls, client.paginated_calls, client.put_calls) == ([], [], [])


_CLOSED_HEAD = "1a1a1a1a1a1a" + "0" * 28
_CLOSED_MR = {"iid": _IID, "sha": _CLOSED_HEAD, "state": "closed", "target_branch": "main"}


class TestFetchPrCarriers:
    """The merged merge requests to the same branch that contain a closed one's head."""

    @staticmethod
    def _candidate(iid: int, **fields: object) -> dict[str, object]:
        return {
            "iid": iid,
            "web_url": f"https://gitlab.example.com/{_SLUG}/-/merge_requests/{iid}",
            "state": "merged",
            "target_branch": "main",
            "merged_at": "2026-11-07T09:57:00.000Z",
            "merge_commit_sha": None,
            "squash_commit_sha": "2a2a2a2a" + "0" * 32,
            **fields,
        }

    def _carriers(self, answer: object):
        client = _FakeClient(get=answer, mr=_MrScript(reads=[_CLOSED_MR]))
        return client, GitLabApiMergeRpc(client).fetch_pr_carriers(slug=_SLUG, pr_id=_IID)

    def test_the_merged_request_to_the_same_branch_is_the_carrier_and_the_request_itself_is_not(self) -> None:
        client, carriers = self._carriers([self._candidate(146), self._candidate(_IID)])

        assert client.get_calls[-1] == f"projects/{_ENCODED}/repository/commits/{_CLOSED_HEAD}/merge_requests"
        assert carriers.carriers == (
            CarrierMerge(
                url=f"https://gitlab.example.com/{_SLUG}/-/merge_requests/146",
                merged_sha="2a2a2a2a" + "0" * 32,
                merged_at="2026-11-07T09:57:00.000Z",
            ),
        )

    def test_the_earliest_merge_wins_and_a_merge_commit_is_the_merged_sha(self) -> None:
        late = self._candidate(160, merged_at="2026-11-09T08:00:00.000Z")
        early = self._candidate(150, merged_at="2026-11-08T08:00:00.000Z", merge_commit_sha="e" * 40)

        _, carriers = self._carriers([late, early])

        assert carriers.first is not None
        assert (carriers.first.url.rsplit("/", 1)[-1], carriers.first.merged_sha) == ("150", "e" * 40)

    @pytest.mark.parametrize(
        "other",
        [
            {"state": "opened"},
            {"target_branch": "integration"},
            {"merge_commit_sha": None, "squash_commit_sha": None},
            {"web_url": ""},
        ],
        ids=["open", "another_branch", "no_merged_sha", "no_address"],
    )
    def test_only_a_merged_request_with_a_merged_sha_to_the_same_branch_carries(self, other: dict[str, object]) -> None:
        _, carriers = self._carriers([self._candidate(146, **other)])

        assert carriers == PrCarriers()

    @pytest.mark.parametrize("mr", [{"state": "closed", "target_branch": "main"}, {"sha": _SHA}, ["not", "an mr"]])
    def test_a_closed_request_with_no_head_or_branch_is_unreadable(self, mr: object) -> None:
        carriers = GitLabApiMergeRpc(_FakeClient(mr=_MrScript(reads=[mr]))).fetch_pr_carriers(slug=_SLUG, pr_id=_IID)

        assert carriers.unreadable
        assert carriers.first is None

    def test_unreadable_when_the_forge_cannot_be_reached(self) -> None:
        assert _rpc(raises=httpx.ConnectError("refused")).fetch_pr_carriers(slug=_SLUG, pr_id=_IID).unreadable

    def test_unreadable_when_the_commit_read_is_not_a_list(self) -> None:
        _, carriers = self._carriers({"message": "404 Commit Not Found"})

        assert carriers.unreadable


@pytest.mark.parametrize("name", ["fetch_required_status_check_contexts", "fetch_workflow_runs_at_head"])
def test_retired_github_only_protocol_members_are_absent_from_gitlab(name: str) -> None:
    assert not hasattr(CodeHostBackend, name)
    assert not hasattr(GitLabApiMergeRpc, name)

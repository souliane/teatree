from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.merge import CodeHostQuery
from teatree.core.merge.bound_token import (
    BoundTokenScopeError,
    GatedWrite,
    bound_merge,
    bound_merge_delegate,
    bound_merge_token,
    bound_token_for,
    delegated_merge_account,
    gated_owner_approval,
    sends_the_gated_write,
)
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.pr_message import PrMessage
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.utils.pr_ref import PrRef


def test_bound_token_resets_on_success_and_exception() -> None:
    assert bound_token_for("group/repo") == ""
    with bound_merge_token("Group/Repo", "PERSON"):
        assert bound_token_for("group/repo") == "PERSON"
        with pytest.raises(BoundTokenScopeError):
            bound_token_for("other/repo")
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(bound_token_for, "group/repo").result() == ""
    assert bound_token_for("group/repo") == ""
    msg = "merge failed"
    with bound_merge_token("group/repo", "PERSON"), pytest.raises(ValueError, match=msg):
        raise ValueError(msg)
    assert bound_token_for("group/repo") == ""


def test_a_delegate_names_the_account_it_merges_as_for_its_own_slug_only() -> None:
    assert delegated_merge_account("group/repo") == ""
    with bound_merge_delegate("Group/Repo", MagicMock(), "the-owner"):
        assert delegated_merge_account("group/repo") == "the-owner"
        assert delegated_merge_account("other/repo") == ""
    assert delegated_merge_account("group/repo") == ""


def test_a_delegate_naming_no_account_is_refused_before_its_scope_opens() -> None:
    with (
        pytest.raises(BoundTokenScopeError, match="names the account"),
        bound_merge_delegate("group/repo", MagicMock(), ""),
    ):
        pytest.fail("the scope must not open")
    assert delegated_merge_account("group/repo") == ""


def _token_seen_by_merge(ref: PrRef) -> str:
    resolution = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.TOKEN, token="OWNER")
    observed: list[str] = []

    def stop_merge(**_kwargs: object) -> None:
        observed.append(bound_token_for(ref.slug))
        msg = "merge stopped"
        raise RuntimeError(msg)

    with (
        patch("teatree.forge_credentials.resolve_slug_token", return_value=resolution),
        patch("teatree.core.merge.execution.CodeHostQuery.for_ref", return_value=CodeHostQuery(ref, MagicMock())),
        patch("teatree.core.merge.execution.assert_merge_provenance_trusted", side_effect=stop_merge),
        pytest.raises(RuntimeError, match="merge stopped"),
    ):
        execute_bound_merge(ref=ref, expected_head_oid="abc")
    return observed[0]


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        pytest.param(None, "OWNER", id="no-scope-binds-the-owner-token"),
        pytest.param(("Group/Repo", "PERSON"), "PERSON", id="caller-scope-for-the-slug-is-kept"),
        pytest.param(("other/repo", "PERSON"), "OWNER", id="scope-for-another-slug-binds-the-owner-token"),
    ],
)
def test_execute_bound_merge_token_scope(scope: tuple[str, str] | None, expected: str) -> None:
    ref = PrRef(slug="group/repo", pr_id=7, host_kind="gitlab")
    with bound_merge_token(*scope) if scope else nullcontext():
        assert _token_seen_by_merge(ref) == expected
    assert bound_token_for(ref.slug) == ""


@contextmanager
def _stubbed_forge() -> Generator[MagicMock]:
    provider = MagicMock()
    owner = ForgeTokenResolution("gitlab_token", "owner", ForgeTokenState.TOKEN, token="OWNER")
    with (
        patch("teatree.core.merge.ci_rollup.get_backend_provider", return_value=provider),
        patch("teatree.core.merge.ci_rollup.resolve_slug_token", return_value=owner),
    ):
        yield provider


def test_query_built_inside_a_bound_scope_uses_the_bound_token() -> None:
    ref = PrRef(slug="group/repo", pr_id=7, host_kind="gitlab")
    with _stubbed_forge() as provider, bound_merge_token("Group/Repo", "PERSON"):
        CodeHostQuery.for_ref(ref)
    assert provider.build_gitlab_host.call_args.kwargs["token"] == "PERSON"


def test_query_for_another_slug_inside_a_bound_scope_is_refused_before_a_host_is_built() -> None:
    ref = PrRef(slug="other/repo", pr_id=7, host_kind="gitlab")
    with _stubbed_forge() as provider, bound_merge_token("group/repo", "PERSON"), pytest.raises(BoundTokenScopeError):
        CodeHostQuery.for_ref(ref)
    provider.build_gitlab_host.assert_not_called()


def test_query_outside_a_bound_scope_keeps_the_owner_route_and_the_scope_does_not_leak() -> None:
    ref = PrRef(slug="group/repo", pr_id=7, host_kind="gitlab")
    with _stubbed_forge() as provider:
        CodeHostQuery.for_ref(ref)
        with bound_merge_token("group/repo", "PERSON"):
            CodeHostQuery.for_ref(ref)
        CodeHostQuery.for_ref(ref)
    tokens = [call.kwargs["token"] for call in provider.build_gitlab_host.call_args_list]
    assert tokens == ["OWNER", "PERSON", "OWNER"]


def test_a_merge_as_the_owner_is_admitted_on_every_check_of_its_one_merge(db: None) -> None:
    checks: list[bool] = []

    def merge(**_kwargs: object) -> object:
        checks.extend(sends_the_gated_write(GatedWrite.MERGE, "group/repo", 7, "abc") for _ in range(2))
        return checks

    backend = MagicMock()
    backend.merge_pr_squash_bound.side_effect = merge
    query = CodeHostQuery(ref=PrRef(slug="Group/Repo", pr_id=7, host_kind="gitlab"), backend=backend)

    with (
        bound_merge_token("group/repo", "PERSON"),
        patch("teatree.core.merge.bound_token.merges_as_the_owner", return_value=True),
    ):
        bound_merge(query, expected_head_oid="abc", message=PrMessage(title="t", body="b"), squash=True)

    assert checks == [True, True]


def test_an_owner_approval_scope_admits_its_one_approval_once() -> None:
    with gated_owner_approval("Group/App", 7, "abc"):
        checks = [sends_the_gated_write(GatedWrite.APPROVE, "group/app", 7, "abc") for _ in range(2)]

    assert checks == [True, False]

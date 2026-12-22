"""Protocol-coverage fitness for the merge-RPC methods.

``runtime_checkable`` only checks method NAMES; these tests additionally pin the
exact keyword-only signature so a drifted parameter (or a removed method on one
host) is caught deterministically. The concrete code host MUST implement the
full :class:`CodeHostBackend` merge-RPC surface — a host that drops a method silently
re-opens the host_kind transport branch in core.
"""

import inspect
from typing import TYPE_CHECKING, cast

import pytest

from teatree.backends.github import GitHubCodeHost
from teatree.backends.gitlab import GitLabCodeHost
from teatree.core.backend_protocols import CodeHostBackend, PrTextWriter

if TYPE_CHECKING:
    from collections.abc import Callable


_MERGE_RPC_SIGNATURES: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    "fetch_live_head_sha": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_merge_state": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_draft_state": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_ownership_facts": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_required_checks_rollup": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_changed_paths": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_content_snapshot": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_carriers": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "fetch_pr_message": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
    ],
    "merge_pr_squash_bound": [
        ("slug", inspect.Parameter.KEYWORD_ONLY),
        ("pr_id", inspect.Parameter.KEYWORD_ONLY),
        ("expected_head_oid", inspect.Parameter.KEYWORD_ONLY),
        ("message", inspect.Parameter.KEYWORD_ONLY),
        ("squash", inspect.Parameter.KEYWORD_ONLY),
    ],
}


def _params(method: object) -> list[tuple[str, inspect._ParameterKind]]:
    sig = inspect.signature(cast("Callable[..., object]", method))
    return [(name, p.kind) for name, p in sig.parameters.items() if name != "self"]


_GITHUB = GitHubCodeHost(token="x")
_GITLAB = GitLabCodeHost(token="x", base_url="https://gitlab.com/api/v4")
BOTH_HOSTS = pytest.mark.parametrize("host", [_GITHUB, _GITLAB], ids=["github", "gitlab"])


def _assert_host_implements_merge_rpc(host: object) -> None:
    for name, expected in _MERGE_RPC_SIGNATURES.items():
        method = getattr(host, name, None)
        assert method is not None, f"{type(host).__name__} is missing {name}"
        assert _params(method) == expected, f"{type(host).__name__}.{name} signature drifted"


@BOTH_HOSTS
def test_the_code_host_implements_every_merge_rpc_method(host: object) -> None:
    _assert_host_implements_merge_rpc(host)


_WAVE2_READ_SIGNATURES: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    "list_unshipped_branches": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
        ("prefix", inspect.Parameter.KEYWORD_ONLY),
    ],
    "list_prs": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
        ("state", inspect.Parameter.KEYWORD_ONLY),
        ("author", inspect.Parameter.KEYWORD_ONLY),
    ],
    "get_pr_diff": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
        ("pr_iid", inspect.Parameter.KEYWORD_ONLY),
    ],
    "list_pr_commits": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
        ("pr_iid", inspect.Parameter.KEYWORD_ONLY),
    ],
    "get_repo": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
    ],
}


def _assert_host_implements_wave2_reads(host: object) -> None:
    for name, expected in _WAVE2_READ_SIGNATURES.items():
        method = getattr(host, name, None)
        assert method is not None, f"{type(host).__name__} is missing {name}"
        assert _params(method) == expected, f"{type(host).__name__}.{name} signature drifted"


@BOTH_HOSTS
def test_the_code_host_implements_every_wave2_read(host: object) -> None:
    _assert_host_implements_wave2_reads(host)


_WAVE2_WRITE_SIGNATURES: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    "create_issue": [
        ("repo", inspect.Parameter.KEYWORD_ONLY),
        ("title", inspect.Parameter.KEYWORD_ONLY),
        ("body", inspect.Parameter.KEYWORD_ONLY),
        ("labels", inspect.Parameter.KEYWORD_ONLY),
    ],
    "post_issue_comment": [
        ("issue_url", inspect.Parameter.KEYWORD_ONLY),
        ("body", inspect.Parameter.KEYWORD_ONLY),
    ],
    "close_issue": [
        ("issue_url", inspect.Parameter.KEYWORD_ONLY),
        ("reason", inspect.Parameter.KEYWORD_ONLY),
        ("comment", inspect.Parameter.KEYWORD_ONLY),
    ],
    "update_issue": [
        ("issue_url", inspect.Parameter.KEYWORD_ONLY),
        ("body", inspect.Parameter.KEYWORD_ONLY),
    ],
    "edit_issue_labels": [
        ("issue_url", inspect.Parameter.KEYWORD_ONLY),
        ("add", inspect.Parameter.KEYWORD_ONLY),
        ("remove", inspect.Parameter.KEYWORD_ONLY),
    ],
}


def _assert_host_implements_issue_writes(host: object) -> None:
    for name, expected in _WAVE2_WRITE_SIGNATURES.items():
        method = getattr(host, name, None)
        assert method is not None, f"{type(host).__name__} is missing {name}"
        assert _params(method) == expected, f"{type(host).__name__}.{name} signature drifted"


@BOTH_HOSTS
def test_the_code_host_implements_every_issue_write(host: object) -> None:
    _assert_host_implements_issue_writes(host)


_ISSUE_SCOPED_READ_SIGNATURES: dict[str, list[tuple[str, inspect._ParameterKind]]] = {
    # The author-scoped issue query the issue-implementer's trusted-author
    # intake selects candidates with. The host MUST carry it: a host that only
    # answers the assignee-scoped query cannot express "issues the trusted human
    # FILED", which is the whole intake predicate.
    "list_assigned_issues": [
        ("assignee", inspect.Parameter.KEYWORD_ONLY),
        ("repo_slugs", inspect.Parameter.KEYWORD_ONLY),
    ],
    "list_authored_issues": [
        ("author", inspect.Parameter.KEYWORD_ONLY),
        ("repo_slugs", inspect.Parameter.KEYWORD_ONLY),
    ],
}


def _assert_host_implements_issue_scoped_reads(host: object) -> None:
    for name, expected in _ISSUE_SCOPED_READ_SIGNATURES.items():
        method = getattr(host, name, None)
        assert method is not None, f"{type(host).__name__} is missing {name}"
        assert _params(method) == expected, f"{type(host).__name__}.{name} signature drifted"


@BOTH_HOSTS
def test_the_code_host_implements_every_issue_scoped_read(host: object) -> None:
    _assert_host_implements_issue_scoped_reads(host)


@BOTH_HOSTS
def test_every_protocol_member_has_the_protocol_signature_on_the_host(host: object) -> None:
    for protocol in (CodeHostBackend, PrTextWriter):
        members = [name for name in vars(protocol) if callable(getattr(protocol, name)) and not name.startswith("_")]
        drifted = [name for name in members if _params(getattr(host, name)) != _params(getattr(protocol, name))]

        assert drifted == [], f"{type(host).__name__} drifted from {protocol.__name__}"
    assert isinstance(host, CodeHostBackend)


@pytest.mark.parametrize(("host", "forge"), [(_GITHUB, "github"), (_GITLAB, "gitlab")], ids=["github", "gitlab"])
def test_the_code_host_names_its_forge(host: object, forge: str) -> None:
    assert getattr(host, "forge", "") == forge

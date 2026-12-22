"""Whether a merge request is ours has one home, ``MergeRequestAuthor.who_wrote``; only the take makes it our ticket.

The guard is by shape, not by name: a second answer reads an author beside an identity source, or reads the owner's
aliases beside the bots declared for a host (``self_identity_set`` and the home's private ``_ForgeSelf`` carry both).
The proof a publish reads (``OwnPrProof.for_author``) is built in the home too. The allowlists are the sites that
answer a different question (who may post, who is asked to review); they are frozen, so a new site goes red.
"""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import every_src_module

HOME_MODULE = "teatree/core/self_forge_identities.py"
PREDICATE = "who_wrote"
TAKING_HOME = ("teatree/loop/own_mr_adoption.py", "_take")

AUTHOR_READS = frozenset({"get_pr_author", "author_of", "author_username", "issue_author_login"})
OWNER_SOURCES = frozenset({"user_identity_aliases", "_configured_aliases"})
BOT_SOURCES = frozenset(
    {"system_logins", "declared_identities_for_url", "declared_bot_logins", "declared_self_identities_raw"}
)
BOTH_SOURCES = frozenset({"self_identity_set", "confirmed_self_identity_set", "_ForgeSelf"})

READS_AN_AUTHOR_AGAINST_AN_IDENTITY = frozenset(
    {
        ("teatree/core/management/commands/_test_plan/evidence_note_check.py", "_refusal"),
        ("teatree/core/management/commands/_test_plan/mr_post.py", "posted_as_its_own_authoring_bot"),
        ("teatree/core/review/review_candidate.py", "should_review_candidate_reasons"),
        ("teatree/core/review/unasked_review.py", "named_reviewers"),
        ("teatree/forge_writes/guard.py", "_vet_comment"),
        ("teatree/forge_writes/guard.py", "_vet_item"),
    }
)
READS_THE_OWNER_AND_THE_BOTS = frozenset(
    {
        ("teatree/backends/github/forge_head_reader.py", "forge_head_for_url"),
        ("teatree/backends/gitlab/approval_at_head.py", "forge_head_for_url"),
        ("teatree/cli/review/postable_gate.py", "check_still_postable"),
        ("teatree/core/management/commands/_test_plan/evidence_note_check.py", "_refusal"),
        ("teatree/core/review/unasked_review.py", "named_reviewers"),
        ("teatree/core/review/verdict_findings_publish.py", "_points_not_on_the_forge"),
        ("teatree/forge_writes/guard.py", "_vet_comment"),
        ("teatree/forge_writes/guard.py", "_vet_item"),
    }
)
ASKS_THE_HOME = frozenset(
    {
        ("teatree/loop/own_mr_adoption.py", "_refusal", PREDICATE),
        ("teatree/core/review/pr_open_state.py", "_is_own_merge_request", PREDICATE),
        ("teatree/loop/scanners/pr_findings.py", "disposition_for_author", PREDICATE),
        ("teatree/loop/scanners/my_prs.py", "_findings_signal", "disposition_for_author"),
        ("teatree/cli/review/own_mr.py", "owner_authored_mr", PREDICATE),
        ("teatree/core/review/review_candidate.py", "prove_own_pr", "for_author"),
        ("teatree/core/review/review_candidate.py", "_is_self_authored", "prove_own_pr"),
        ("teatree/loop/scanners/pr_sweep_decision.py", "pr_authored_by_self", PREDICATE),
        ("teatree/loop/scanners/my_prs.py", "_inventory_entry", PREDICATE),
        ("teatree/loop/scanners/my_prs.py", "_collect_unique_prs", PREDICATE),
        ("teatree/approvals/owner_approval.py", "a_persons_factory_mr", PREDICATE),
        ("teatree/cli/review/shape_gate.py", "is_colleague_mr", PREDICATE),
        ("teatree/core/review/review_candidate.py", "should_review_candidate_reasons", PREDICATE),
        ("teatree/core/worktree/branch_owner.py", "_records_branch", "branch_for_repository"),
        ("teatree/core/runners/provision.py", "_preflight_repositories", "branch_for_repository"),
        ("teatree/loop/scanners/pr_sweep_reporting.py", "inventory_entry", PREDICATE),
        ("teatree/backends/loader.py", "get_code_host_for_url", "matches_configured_host"),
        ("teatree/core/overlay_loader.py", "_overlay_for_pr_host", "matches_configured_host"),
        ("teatree/core/review/nag_owed.py", "forge_current_approvers", PREDICATE),
    }
)


def _functions() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path, tree in every_src_module():
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                yield path, node


def _names(function: ast.AST) -> set[str]:
    return {
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute | ast.Name)
    }


def _called(function: ast.AST) -> set[str]:
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name)
    }


def _outside_the_home() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    return ((path, function) for path, function in _functions() if path != HOME_MODULE)


def test_no_other_function_reads_an_author_against_an_identity_source() -> None:
    sources = OWNER_SOURCES | BOT_SOURCES | BOTH_SOURCES
    readers = {
        (path, function.name)
        for path, function in _outside_the_home()
        if (names := _names(function)) & AUTHOR_READS and names & sources
    }

    assert readers == READS_AN_AUTHOR_AGAINST_AN_IDENTITY


def test_no_other_function_reads_the_owners_aliases_beside_the_bots_declared_for_a_host() -> None:
    readers = {
        (path, function.name)
        for path, function in _outside_the_home()
        if (names := _names(function)) & BOTH_SOURCES or (names & OWNER_SOURCES and names & BOT_SOURCES)
    }

    assert readers == READS_THE_OWNER_AND_THE_BOTS


def test_the_take_the_scanner_the_own_merge_request_check_and_the_disposition_ask_the_home() -> None:
    calls = {(path, function.name): _called(function) for path, function in _functions()}

    assert {(path, name, callee) for path, name, callee in ASKS_THE_HOME if callee in calls.get((path, name), ())} == (
        ASKS_THE_HOME
    )
    assert {path for (path, name) in calls if name == PREDICATE} == {HOME_MODULE}


def test_only_the_taking_turns_a_row_into_our_merge_requests_author_ticket() -> None:
    callers = {
        (path, function.name)
        for path, function in _functions()
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "take_as_our_merge_request"
            for node in ast.walk(function)
        )
    }

    assert callers == {TAKING_HOME}


def test_the_own_request_readers_use_the_forge_payload_author_reader() -> None:
    calls = {(path, function.name): _called(function) for path, function in _functions()}

    for path, name in (
        ("teatree/loop/own_mr_adoption.py", "take_our_merge_request"),
        ("teatree/loop/scanners/pr_sweep_github.py", "_summary"),
        ("teatree/loop/scanners/pr_sweep_gitlab.py", "_decode_mr"),
        ("teatree/loop/scanners/my_prs.py", "_collect_unique_prs"),
        ("teatree/loop/scanners/my_prs.py", "_inventory_entry"),
        ("teatree/core/review/review_candidate.py", "should_review_candidate_reasons"),
    ):
        assert "author_of" in calls[path, name], (path, name)

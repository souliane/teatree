"""The merge critic brief's rounds of its own merge request and the tests no round has touched since a pass."""

import logging
from pathlib import Path

from teatree.agent_sandbox.push_gates import TRUSTED_GATES
from teatree.brief_fencing.untrusted_text import fence
from teatree.core.models import CriticVerdict, Ticket
from teatree.forge_client.gitlab_merge_request import GitLabMergeRequest
from teatree.merge_critic.critic_lineage import MergeLineage
from teatree.merge_gates.delta_carryover import changed_test_names, is_test_path

logger = logging.getLogger(__name__)

NIT_TEXT_RULE = (
    "NIT TEXT: a NIT on the factory's own merge request is recorded, never posted, and it is kept as a note if it "
    "reads as chatter or an unbacked claim: put code tokens in backticks (`@override`, not a bare at-name), name no "
    "person, Slack ts or tracker id, and say what the code does rather than that something is missing."
)

_TEST_VALUE = "test_value"
_UNCHANGED = "UNCHANGED SINCE THE LAST PASS"
_TEST_RETENTION_RULE = (
    "Each kept test must kill a mutant no other kept test kills. "
    "Delete a listed test unless its justification explains what no source mutant can express."
)


def merge_test_value_rules() -> list[str]:
    return [
        (
            "A redundant_with row needs a blocking test_value point citing its test node; a duplicate definition "
            "needs a blocking cleanliness point citing its file:line."
        ),
        (
            "`test_value` is BOTH directions: a VACUOUS test (asserts nothing that could fail — a tautology, the "
            "framework, a mock talking to a mock) FAILS, AND a BLOATED test set (redundant permutations beyond the "
            "ratified strategy, same behavior/same failure mode in different dressing) FAILS; the "
            "coverage-that-matters from the strategy must be present with no undeclared redundant tests."
        ),
    ]


def merge_cleanliness_rules() -> list[str]:
    return [
        (
            "`cleanliness` is the CLAUDE.md bar: full typing (no smuggled Any), composition over inheritance, Django "
            "conventions, self-documenting names, no parallel mechanism where a substrate convention exists, "
            "docs/BLUEPRINT left consistent."
        )
    ]


def mutant_table_lines() -> list[str]:
    return [
        (
            "MUTANT TABLE, for merge requests on the factory's own repositories only (skip it on any other): "
            "mutation findings are advisory while the engine's speed and precision are being validated. "
            "The critic's test_value and cleanliness checks still apply independently."
        ),
        (
            "1. To investigate, commit then run `t3 teatree mutant_table measure --expect-sha <head>`. "
            "It runs in a scratch worktree."
        ),
        (
            "2. Run `t3 teatree mutant_table show`. Review listed tests against the strategy and their "
            "assertions; a listing alone does not prove redundancy or vacuity."
        ),
        (
            "3. Record what a listed test pins with `t3 teatree mutant_table justify <node> --why <reason>`. "
            "Editing the test voids the justification."
        ),
        (
            "4. `t3 push` and the pre-push hook warn about listed tests, missing tables and unreadable results "
            "without blocking the push. Report unmeasured tests honestly. The critic never sees this table."
        ),
    ]


def coding_self_check() -> list[str]:
    return [
        *merge_test_value_rules(),
        *merge_cleanliness_rules(),
        _TEST_RETENTION_RULE,
        *mutant_table_lines(),
    ]


def worker_owned_gates_rule() -> str:
    ids = ", ".join(f"`{Path(script).stem}`" for script in TRUSTED_GATES)
    return (
        f"The worker runs the push gates {ids} fail-closed before every push. Report the SHA `t3 tool verify-gates` "
        "measured, its exit code and every failing hook id in `commands_executed`. When every failing hook id is "
        f"one of {ids}, add no `tests_run` row for verify-gates; any other failing hook, at the commit, pre-push "
        "or manual stage, is a failed `tests_run` row."
    )


def verification_self_check() -> list[str]:
    return [
        "",
        (
            "MERGE CRITIC SELF-CHECK for the tested head: the cold critic judges these rules, so the head you pass "
            "must already meet them:"
        ),
        *merge_test_value_rules(),
        *merge_cleanliness_rules(),
        _TEST_RETENTION_RULE,
        worker_owned_gates_rule(),
        (
            "For merge requests on the factory's own repositories only: mutation findings are advisory. When measured, "
            "use "
            "`t3 teatree mutant_table measure --expect-sha <head>` at the tested head and report each test's "
            "result. `t3 teatree mutant_table check` warns without blocking. An unavailable measurement is "
            "reported as unmeasured, never as a pass."
        ),
    ]


def prior_rounds_block(ticket: Ticket, head: str) -> str:
    rounds = MergeLineage.read(ticket, head).rounds
    if not rounds:
        return "PRIOR ROUNDS: no earlier merge verdict on this merge request's branch."
    lines = [
        f"- {verdict.head_sha[:8]} {item.slug} {'failed' if item.is_fail() else 'passed'}: "
        f"{item.citation.replace(chr(10), chr(10) + '    ')}"
        for verdict in rounds
        for item in verdict.item_verdicts()
    ]
    return "\n".join(
        [
            "PRIOR ROUNDS on this merge request's branch, oldest first. Stay consistent with them:",
            fence("prior merge verdicts", "\n".join(lines)),
        ]
    )


def _last_pass(ticket: Ticket, head: str) -> CriticVerdict | None:
    for verdict in reversed(MergeLineage.read(ticket, head).rounds):
        passed = any(item.slug == _TEST_VALUE and not item.is_fail() for item in verdict.item_verdicts())
        if passed and verdict.head_sha != head:
            return verdict
    return None


def _changed_since(merge_request: GitLabMergeRequest, passed: str, head: str) -> list[str]:
    comparison = merge_request.compare(passed, head)
    if comparison.get("compare_timeout"):
        msg = f"the forge timed out comparing {passed[:8]} with {head[:8]}"
        raise TimeoutError(msg)
    diffs = comparison.get("diffs")
    if not isinstance(diffs, list):
        msg = "forge comparison has no diff list"
        raise TypeError(msg)
    changed: list[str] = []
    for entry in diffs:
        path = str(entry.get("new_path") or "")
        if not is_test_path(path) or entry.get("deleted_file"):
            continue
        before = "" if entry.get("new_file") else merge_request.file_text(str(entry.get("old_path") or path), passed)
        changed += [f"{path}::{name}" for name in changed_test_names(before, merge_request.file_text(path, head))]
    return changed


def unchanged_since_pass_block(merge_request: GitLabMergeRequest, ticket: Ticket, head: str) -> str:
    passed = _last_pass(ticket, head)
    if passed is None:
        return f"{_UNCHANGED}: no earlier round passed `test_value`, so no test is protected."
    try:
        changed = _changed_since(merge_request, passed.head_sha, head)
    except Exception as unreadable:
        logger.exception("merge critic contract: cannot compare %s to %s", passed.head_sha[:8], head[:8])
        return (
            f"{_UNCHANGED}: unavailable: {type(unreadable).__name__}: {unreadable} — no test is protected this round."
        )
    return (
        f"{_UNCHANGED} (`test_value` passed at {passed.head_sha[:8]}): every test function not named here is "
        f"unchanged since then. Changed or added since: {', '.join(changed) or 'none'}. A new `test_value` finding "
        "on any other test must start `WHY-NEW:` and say what changed."
    )

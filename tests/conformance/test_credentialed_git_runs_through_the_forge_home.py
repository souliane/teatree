"""A fetch, ls-remote, push, clone or pull names its remote only through the one home of credentialed git.

``teatree.utils.git_forge.ForgeGit`` runs such a git in the checkout, or where runs write the checkouts in the
repository's own copy; a caller says where the remote goes with ``REMOTE`` or ``PUSH_REMOTE``. Any other argument list
that starts a transfer verb is either the home itself, a named exemption that is no checkout's transfer, or a site
still on the ledger of those not yet moved, which may only shrink.
"""

import ast
from collections import Counter
from pathlib import Path

import pytest

from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src"
_TRANSFER_VERBS = frozenset({"fetch", "ls-remote", "push", "clone", "pull"})
_ROUTED = frozenset({"REMOTE", "PUSH_REMOTE"})
_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree"})

#: The home: the copy's own fill, the bridge back to the checkout, the hooks verdict asked of the checkout, and the
#: ``ls-remote --get-url`` that tells whether git would send a listing at the push address elsewhere.
_HOME = {"teatree/utils/git_forge.py": 4, "teatree/utils/git_containment/mirror.py": 1}
#: Literals that start no transfer from a checkout, each with why.
_EXEMPT = {
    "teatree/agent_sandbox/git_guard.py": (1, "the run pod's guard judging a run's own push"),
    "teatree/agent_sandbox/hook_mirrors.py": (1, "the account's own bare hook repositories, not a checkout"),
    "teatree/backends/github/app_manifest.py": (1, "a permission vocabulary"),
    "teatree/core/fleet/claim.py": (1, "the claim's fetch options, every use of which names REMOTE"),
    "teatree/core/intake/github_events.py": (2, "an event vocabulary"),
    "teatree/core/management/commands/_e2e_runners.py": (3, "a CLI path its route sends to a run pod"),
    "teatree/cli/ci.py": (1, "a CLI path its route decides"),
    "teatree/eval/ephemeral_checkout.py": (2, "a scratch clone of the source tree for one eval run"),
    "teatree/eval/git_fixture.py": (2, "invented origins for an eval scenario"),
    "teatree/eval/regression_corpus_fixtures.py": (6, "invented origins for the regression corpus"),
    "teatree/forge_identity/introspect_github.py": (2, "a role vocabulary"),
    "teatree/loops/dream/automation_ask.py": (1, "a skill catalogue vocabulary"),
    "teatree/session_guard/session_actions.py": (1, "a session guard parser"),
    "teatree/started_tickets/parks.py": (2, "a park cause vocabulary"),
    "teatree/started_tickets/recovery.py": (1, "a recovery cause pattern"),
}
#: Transfer sites not moved to the home yet. Moving one removes its row; a new transfer site fails this pin.
_NOT_YET_MOVED = {
    "teatree/agent_sandbox/ref_prefetch.py": 1,
    "teatree/agents/coordinator_recent_work.py": 1,
    "teatree/cleanup_proof/live_remote.py": 2,
    "teatree/core/gates/clone_guard.py": 1,
    "teatree/core/gates/forge_scan_index.py": 1,
    "teatree/core/gates/orphan_guard.py": 1,
    "teatree/core/merge/git_lineage.py": 2,
    "teatree/core/merge/head_overlap.py": 1,
    "teatree/core/migration_leaf_probe.py": 1,
    "teatree/core/review/review_delta.py": 1,
    "teatree/core/worktree/branch_currency.py": 2,
    "teatree/loop/scanners/pull_main_clone.py": 2,
    "teatree/loop/scanners/queued_task_freshness.py": 1,
    "teatree/merge_gates/merge_request_review_head.py": 1,
    "teatree/merge_gates/resurrected_tests.py": 1,
    "teatree/provisioning/skill_pin.py": 1,
    "teatree/provisioning/skill_provenance.py": 1,
    "teatree/utils/git_remote_ops.py": 1,
    "teatree/utils/git_sync.py": 4,
    "teatree/utils/review_checkout.py": 1,
}


def _leading_verb(words: list[str | None]) -> str | None:
    """The first word that is neither an option nor an option's value, after an optional ``git``."""
    rest = words[1:] if words[:1] == ["git"] else words
    skip = False
    for word in rest:
        if skip:
            skip = False
        elif word is None:
            return None
        elif word in _VALUE_OPTIONS:
            skip = True
        elif not word.startswith("-"):
            return word
    return None


def _named(nodes: list[ast.expr]) -> set[str]:
    return {node.id for node in nodes if isinstance(node, ast.Name)} | {
        node.attr for node in nodes if isinstance(node, ast.Attribute)
    }


def _words_of(node: ast.AST) -> list[ast.expr] | None:
    if isinstance(node, ast.List | ast.Tuple):
        return node.elts
    if isinstance(node, ast.Call) and "git" in getattr(node.func, "id", getattr(node.func, "attr", "")).lower():
        args = list(node.args)
        while args and not isinstance(args[0], ast.Constant):
            args = args[1:]
        return args
    return None


def unrouted_transfers(source: str) -> int:
    count = 0
    for node in ast.walk(ast.parse(source)):
        if (words := _words_of(node)) is None:
            continue
        texts = [
            word.value if isinstance(word, ast.Constant) and isinstance(word.value, str) else None for word in words
        ]
        if _leading_verb(texts) in _TRANSFER_VERBS and not _named(words) & _ROUTED:
            count += 1
    return count


def _found() -> dict[str, int]:
    counts: Counter[str] = Counter()
    for path in python_files(_SRC):
        if found := unrouted_transfers(path.read_text(encoding="utf-8")):
            counts[path.relative_to(_SRC).as_posix()] = found
    return dict(counts)


def test_every_transfer_git_goes_through_the_home_or_is_named_here() -> None:
    expected = {**_HOME, **{name: count for name, (count, _why) in _EXEMPT.items()}, **_NOT_YET_MOVED}

    assert _found() == expected


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ('run(["git", "-C", repo, "fetch", "origin", "main"])\n', 1),
        ('run_with_status(repo=repo, args=["ls-remote", "--heads", "origin"])\n', 1),
        ('_git(repo, "push", "origin", spec)\n', 1),
        ('OPTIONS = ("-c", "gc.auto=0", "fetch", "--quiet")\n', 1),
        ('ForgeGit(repo).run(["fetch", REMOTE, "main"])\n', 0),
        ('ForgeGit(repo).run(["ls-remote", PUSH_REMOTE, ref])\n', 0),
        ('run(["git", "-C", repo, "rev-parse", "HEAD"])\n', 0),
        ('CAUSES = ("checkout", "push")\n', 0),
    ],
    ids=["fetch", "args-keyword", "positional-verb", "options-tuple", "routed", "routed-push", "read", "vocabulary"],
)
def test_the_walk_finds_a_transfer_argument_list_and_passes_a_routed_one(source: str, found: int) -> None:
    assert unrouted_transfers(source) == found

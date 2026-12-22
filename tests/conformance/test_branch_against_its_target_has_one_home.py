"""A branch is judged and brought current against its target in one place each.

A remote's tip, and a branch's merge base on it, are read in ``utils/default_tip.py``; the target is merged into a
ticket's checkout in ``utils/target_merge.py``, never while ``core/worktree/ticket_branch.py``'s hold keeps the ticket's
branch as it is; the protected CI files a branch changes are told in ``forge_writer/rules/push.py``.
A second reader is a second base a push or a merge request's text could be judged against, and a second merge a second
way to bring the target in (or to rebase onto it).
"""

import ast
from collections.abc import Callable, Iterable

from tests.conformance._src_tree import every_src_module, walk_nodes

TIP_HOME = "teatree/utils/default_tip.py"
#: A checkout asks ``ForgeGit`` (where the push goes); the push rule asks with its caller's run.
TIP_ASKERS = {"teatree/utils/git_forge.py", "teatree/forge_writer/rules/push.py"}
#: What reads a tip of the remote: the home, the checkout's two entries, and a fetch of a branch.
REMOTE_TIP_READS = ("remote_tip", "default_tip", "branch_tip", "fetch_here", "fetch_target")
BASE_TAKERS = {
    "teatree/core/review/branch_change.py",
    "teatree/core/gates/guard_rail_ratchet_gate.py",
    "teatree/forge_writer/rules/push.py",
}
#: The fleet claim reads the default branch's name with its tip, in the claim's own repository copy.
FLEET_CLAIM = "teatree/core/fleet/claim.py"
MERGE_HOME = "teatree/utils/target_merge.py"
#: A split ticket's parts, and the remote copy of the same branch: neither brings the target in.
OTHER_MERGES = {
    "teatree/core/push/opening_merge.py",
    "teatree/core/task_parts/integrate.py",
    "teatree/started_tickets/push_job.py",
}
HOLD_HOME = "teatree/core/worktree/ticket_branch.py"
#: The model merges for the red merge request's update, whose dispatch asks the hold first.
MERGE_MODEL = "teatree/core/models/branch_update_attempt.py"
#: A landing round merges each member's head into its own round branch, which is no ticket branch.
ROUND_ASSEMBLY = "teatree/core/merge/landing_round.py"
MERGE_CALLERS = {HOLD_HOME, "teatree/loop/fix_dispatch.py"}
CI_HOME = "teatree/forge_writer/rules/push.py"
#: ``workspace finalize`` squashes and rebases through this one helper.
REBASE_HOME = "teatree/utils/git_sync.py"


def _words(node: ast.AST) -> list[str]:
    parts = node.args if isinstance(node, ast.Call) else getattr(node, "elts", [])
    return [part.value for part in parts if isinstance(part, ast.Constant) and isinstance(part.value, str)]


def _argv(call: ast.Call) -> set[str]:
    """Every string in *call*'s arguments, however they are spelled: in a list, a keyword or a conditional."""
    given = [*call.args, *(keyword.value for keyword in call.keywords)]
    return {
        node.value
        for part in given
        for node in ast.walk(part)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _files(found: Callable[[ast.AST], bool], modules: Iterable[tuple[str, ast.Module]] = ()) -> set[str]:
    return {name for name, tree in (modules or every_src_module()) if any(found(node) for node in walk_nodes(tree))}


def _reads_the_default_tip(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and {"ls-remote", "HEAD"} <= _argv(node)


def _calls(node: ast.AST, *names: str) -> bool:
    called = {getattr(node.func, "id", ""), getattr(node.func, "attr", "")} if isinstance(node, ast.Call) else set()
    return bool(called & set(names))


def _asks_for_the_default_tip(node: ast.AST) -> bool:
    return _calls(node, "remote_tip")


def _reads_a_remote_tip(node: ast.AST) -> bool:
    return _calls(node, *REMOTE_TIP_READS)


def _takes_a_merge_base(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    words = _argv(node)
    return ("merge-base" in words and "--is-ancestor" not in words) or _calls(node, "merge_base")


def _bases_on_the_tip(node: ast.AST) -> bool:
    return _calls(node, "base_of")


def _merges_the_target_in(node: ast.AST) -> bool:
    return _calls(node, "merge_fetched_target", "merge_target")


def _asks_the_hold(node: ast.AST) -> bool:
    return _calls(node, "branch_hold")


def _gated_merge(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "merge"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "gated_write"
    )


def _judges_ci_files(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "protected_among"


def _rebase_argv(node: ast.AST) -> bool:
    words = _words(node)
    return isinstance(node, ast.List | ast.Tuple) and bool(words) and words[0] == "rebase"


def test_only_the_home_reads_the_remote_default_tip() -> None:
    assert _files(_reads_the_default_tip) == {TIP_HOME, FLEET_CLAIM}


def test_only_the_forge_home_and_the_push_rule_ask_for_the_default_tip() -> None:
    assert _files(_asks_for_the_default_tip) == TIP_ASKERS


def test_no_code_that_reads_the_remote_target_takes_a_merge_base_but_on_the_tip_the_home_read() -> None:
    assert _files(_reads_a_remote_tip) & _files(_takes_a_merge_base) == set()
    assert _files(_bases_on_the_tip) == BASE_TAKERS


def test_only_the_home_merges_the_target_into_a_ticket_checkout() -> None:
    assert _files(_gated_merge) == {MERGE_HOME, *OTHER_MERGES}


def test_every_merge_of_the_target_into_a_ticket_branch_asks_the_one_hold_first() -> None:
    merging = _files(_merges_the_target_in) - {MERGE_MODEL, ROUND_ASSEMBLY}

    assert merging == MERGE_CALLERS
    assert merging <= _files(_asks_the_hold)


def test_only_the_push_rule_tells_which_ci_files_a_branch_changes() -> None:
    assert _files(_judges_ci_files) == {CI_HOME}


def test_no_code_rebases_but_the_one_helper() -> None:
    assert _files(_rebase_argv) == {REBASE_HOME}


def test_the_scans_see_a_second_reader_merge_judge_and_rebase() -> None:
    planted = ast.parse(
        'tip = run("ls-remote", "origin", "HEAD")\n'
        'held = remote_tip(run, "origin")\n'
        'done = gated_write.merge(repo, ["--no-edit", "origin/main"])\n'
        "changed = ci_files.protected_among(project, paths)\n"
        'run_strict(repo=repo, args=["rebase", "origin/main"])\n'
        'update = merge_fetched_target(repo, "origin/main")\n'
        'held = branch_hold(ticket, phase="coding")\n'
        'fetched = ForgeGit(repo, "origin").fetch_here(f"refs/heads/{name}", f"refs/remotes/origin/{name}")\n'
        'base = git.run(repo=repo, args=["merge-base", target, branch])\n'
    )
    scans = (_reads_the_default_tip, _asks_for_the_default_tip, _gated_merge, _judges_ci_files, _rebase_argv)

    for found in (*scans, _merges_the_target_in, _asks_the_hold, _reads_a_remote_tip, _takes_a_merge_base):
        assert _files(found, [("second.py", planted)]) == {"second.py"}

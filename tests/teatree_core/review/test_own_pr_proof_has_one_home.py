# test-path: cross-cutting — it scans every module under src/teatree for who decides that a pull request is ours.
"""Whether a pull request is ours is decided in one function; its callers read the answer, never redo it."""

import ast
from pathlib import Path

import teatree

SRC = Path(teatree.__file__).parent
HOME = ("core/review/review_candidate.py", "prove_own_pr")
READS_ONLY_OUR_AUTHORS = ("core/review/verdict_findings_publish.py", "_points_not_on_the_forge")


def _functions_calling(name: str) -> set[tuple[str, str]]:
    found = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)):
            calls = (call for call in ast.walk(function) if isinstance(call, ast.Call))
            if any(
                (call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")) == name
                for call in calls
            ):
                found.add((path.relative_to(SRC).as_posix(), function.name))
    return found


def test_the_proof_is_built_once_by_the_identity_home_for_the_one_reader_of_the_forge_author() -> None:
    assert _functions_calling("for_author") == {HOME}


def test_the_hosts_own_login_is_confirmed_outside_the_home_only_by_the_one_reader_of_our_authors() -> None:
    confirming = _functions_calling("confirmed_self_identity_set")

    assert {site for site in confirming if not site[0].startswith("core/self_forge_identities")} == {
        READS_ONLY_OUR_AUTHORS
    }


def test_the_proof_and_its_readers_never_compare_an_author_themselves() -> None:
    assert not _functions_calling("self_identity_set") & {HOME}
    assert not any(
        module in {"core/review/nit_lane.py", "core/review/verdict_findings_publish.py"}
        for module, _function in _functions_calling("is_self_authored")
    )

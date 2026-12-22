# test-path: cross-cutting — a fitness test over hooks/scripts/, which has no src/teatree/ mirror.
"""What two hook modules need has one home that both import, never a copy in each.

The gates live in many small modules, and a copied helper drifts from its original
with no arbiter. Two helpers decide whether a gate looks at the right thing at all:
the transcript walk to the start of the current turn (past ``tool_result`` entries;
without that the consideration Stop gate is inert on every tool-using turn), and the
resolver of the directory a commit lands in (without it the unknown-repo push gate
would classify the session's repository instead of the pushed one).

These two assertions are the arbiter. They read source, not
behaviour, because the failure mode is a NEW copy — which by construction no
behavioural test covers yet.
"""

import ast
from pathlib import Path

import pytest

_HOOK_SCRIPTS = Path(__file__).resolve().parent.parent / "hooks" / "scripts"

#: The gates that decide WHICH repo a git command writes to. Each must ask the
#: one canonical static resolver. The roster is explicit because reading the
#: ambient cwd is legitimate elsewhere — the quote gate passes it
#: as an INPUT to a resolver rather than using it as the answer.
_GIT_TARGET_GATES: tuple[str, ...] = (
    "main_clone_guard.py",
    "unknown_repo_push_gate.py",
)


def _hook_modules() -> list[Path]:
    return sorted(_HOOK_SCRIPTS.rglob("*.py"))


def _names_used(node: ast.AST) -> set[str]:
    return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)} | {
        sub.attr for sub in ast.walk(node) if isinstance(sub, ast.Attribute)
    }


def _is_turn_boundary_walk(func: ast.FunctionDef) -> bool:
    """Whether *func* walks a transcript newest→oldest and STOPS at a ``user`` entry.

    The three marks together: a ``reversed(...)`` loop, a comparison against the
    ``"user"`` role, and a ``break`` that ends the turn there. A phase-partition
    walk with role cursors (no ``break``) is a different shape and is not claimed.
    """
    has_reversed_loop = any(
        isinstance(sub, ast.For)
        and isinstance(sub.iter, ast.Call)
        and isinstance(sub.iter.func, ast.Name)
        and sub.iter.func.id == "reversed"
        for sub in ast.walk(func)
    )
    compares_user = any(
        isinstance(sub, ast.Constant) and sub.value == "user" for sub in ast.walk(func) if isinstance(sub, ast.Constant)
    )
    breaks = any(isinstance(sub, ast.Break) for sub in ast.walk(func))
    return has_reversed_loop and compares_user and breaks


def _turn_boundary_walks() -> list[tuple[Path, ast.FunctionDef]]:
    found: list[tuple[Path, ast.FunctionDef]] = []
    for path in _hook_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += [
            (path, node)
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and _is_turn_boundary_walk(node)
        ]
    return found


class TestOneTurnBoundaryPredicate:
    def test_the_walks_exist_at_all(self) -> None:
        """Guards the detector itself: an assertion over an empty set proves nothing."""
        assert _turn_boundary_walks(), "no turn-boundary walk found — the AST detector no longer matches"

    def test_every_walk_consumes_the_shared_tool_result_predicate(self) -> None:
        offenders = [
            f"{path.name}:{func.name}"
            for path, func in _turn_boundary_walks()
            if "is_tool_result_only" not in _names_used(func)
        ]
        assert not offenders, (
            "a transcript walk ends the turn at a `user` entry without asking "
            f"`question_gates.is_tool_result_only`: {offenders}. A tool RESULT is a `user` "
            "entry, so such a walk cuts the turn at its first tool call and projects nothing."
        )


class TestOneCommitTargetResolver:
    @pytest.mark.parametrize("module", _GIT_TARGET_GATES)
    def test_git_target_gate_uses_the_canonical_resolver(self, module: str) -> None:
        source = (_HOOK_SCRIPTS / module).read_text(encoding="utf-8")
        assert "resolve_commit_dir" in source, (
            f"{module} decides which repo a git command writes to, so it must resolve that dir "
            "through `teatree.hooks._commit_repo_dir.resolve_commit_dir` — the ambient cwd is the "
            "SESSION's repo, and a session commits and pushes elsewhere all day."
        )

import ast
import re
import tomllib
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"

USER_FACING = (
    "core/review/self_review_note.py",
    "core/review/verdict_findings_publish.py",
    "core/review/mr_state_question.py",
    "loop/scanners/review_request_send.py",
    "smoke/smoke_ticket.py",
    "smoke/smoke_followup.py",
    "cli/django_groups.py",
    "core/management/commands/_ship/gates.py",
    "core/models/self_review.py",
    "core/models/task_phase_disposition.py",
    "agents/docs_refresh_input.py",
)
ROUTED_THROUGH_THE_HOME = (
    "core/review/self_review_note.py",
    "smoke/smoke_ticket.py",
    "smoke/smoke_followup.py",
    "dash/selectors.py",
    "dash/ticket_detail.py",
    "agents/docs_refresh_input.py",
)
STORED_IDENTIFIERS = (
    "<!-- teatree-self-review:",
    "self-review-repeat:",
    "self-review-repeated-blocker",
    "self-reviewer-task-",
    "Self-review owed before the MR opens",
)
_PHRASE = re.compile(r"self[- ]review", re.IGNORECASE)


def _docstring_nodes(tree: ast.Module) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, owners)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }


def _log_call_args(tree: ast.Module) -> set[int]:
    return {
        id(sub)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "logger"
        for sub in ast.walk(node)
    }


def _marker_names(tree: ast.Module) -> set[int]:
    """The argument of ``marker(...)``: the name a hidden marker carries, stored and never read by a person."""
    return {
        id(node.args[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "marker" and node.args
    }


def _spelled_texts(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skipped = _docstring_nodes(tree) | _log_call_args(tree) | _marker_names(tree)
    texts = []
    for node in ast.walk(tree):
        if id(node) in skipped or not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        rest = node.value
        for stored in STORED_IDENTIFIERS:
            rest = rest.replace(stored, "")
        if _PHRASE.search(rest):
            texts.append(node.value)
    return texts


@pytest.mark.parametrize("module", USER_FACING)
def test_text_a_person_reads_says_code_review(module: str) -> None:
    assert _spelled_texts(SRC / module) == []


@pytest.mark.parametrize("module", ROUTED_THROUGH_THE_HOME)
def test_the_wording_is_taken_from_its_one_home(module: str) -> None:
    assert "code_review_wording" in (SRC / module).read_text(encoding="utf-8")


def test_loop_descriptions_say_code_review() -> None:
    # replaces_description is the text stored rows still carry, so it keeps its shipped wording.
    loops = tomllib.loads((SRC / "config" / "defaults.toml").read_text(encoding="utf-8"))["loops"]
    assert [name for name, loop in loops.items() if _PHRASE.search(str(loop.get("description", "")))] == []

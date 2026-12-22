"""Text that defers work is published only with the open obligation that carries it."""

import ast
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import pytest
from django.test import TestCase

from teatree.core.gates.pr_creation_refusal import pr_text_refusal
from teatree.core.modelkit import gate_registry
from teatree.core.publishing.deferral import deferral_refusal

OPEN = 12
CLOSED = 13
SRC = Path(__file__).resolve().parents[3] / "src" / "teatree" / "core"


@pytest.fixture
def ledger() -> Iterator[None]:
    with mock.patch.dict(gate_registry._REGISTRY):
        gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == OPEN)
        yield


@pytest.mark.usefixtures("ledger")
def test_text_that_defers_nothing_is_published_as_written() -> None:
    assert deferral_refusal("Adds the retry and its test; nothing is left over.") is None


@pytest.mark.usefixtures("ledger")
@pytest.mark.parametrize(
    "phrase", ["A follow-up fixes it", "to be done later", "the loop is not wired", "after monitoring a week"]
)
def test_each_deferring_phrase_is_refused_without_an_open_obligation_and_accepted_with_one(phrase: str) -> None:
    assert deferral_refusal(phrase) is not None
    assert deferral_refusal(f"{phrase} (obligation:{OPEN})") is None


@pytest.mark.usefixtures("ledger")
def test_a_closed_or_unknown_obligation_does_not_carry_the_deferral() -> None:
    refusal = deferral_refusal(f"Do it later, see obligation:{CLOSED}.")

    assert refusal is not None
    assert "'later'" in refusal
    assert "obligation:<id>" in refusal


@pytest.mark.usefixtures("ledger")
def test_a_phrase_inside_code_is_not_a_deferral() -> None:
    assert deferral_refusal("Renames `later_than` and\n```\nfollow_up = 1\n```\n") is None


def test_a_core_with_no_ledger_has_nothing_to_cite_so_it_refuses_nothing() -> None:
    with mock.patch.dict(gate_registry._REGISTRY):
        gate_registry._REGISTRY.pop((gate_registry.RESOLVER, gate_registry.OPEN_OBLIGATION), None)

        assert deferral_refusal("A follow-up fixes it") is None


class TestAPullRequestTextIsRefusedThroughTheFunctionBothChokepointsCall(TestCase):
    def test_a_deferral_needs_an_open_obligation_and_one_is_accepted(self) -> None:
        with mock.patch.dict(gate_registry._REGISTRY):
            gate_registry.register_resolver(gate_registry.OPEN_OBLIGATION, lambda pk: pk == OPEN)

            refused = pr_text_refusal(title="feat: retry", description="The rest comes later.")
            cited = pr_text_refusal(title="feat: retry", description=f"The rest comes later: obligation:{OPEN}.")

        assert (refused or "").startswith("PR creation refused:")
        assert cited is None


def _calls_of(relative: str, name: str) -> int:
    tree = ast.parse((SRC / relative).read_text(encoding="utf-8"))
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
    )


@pytest.mark.parametrize(
    "chokepoint",
    [
        "runners/ship.py",
        "management/commands/_ensure_pr.py",
        "review/mr_text.py",
        "push/new_merge_request.py",
    ],
)
def test_every_pull_request_chokepoint_applies_the_one_text_refusal_and_never_the_owner_words_check_alone(
    chokepoint: str,
) -> None:
    assert _calls_of(chokepoint, "pr_text_refusal") + _calls_of(chokepoint, "pr_publication_refusal") >= 1
    assert _calls_of(chokepoint, "owner_words_pr_refusal") == 0


@pytest.mark.usefixtures("ledger")
@pytest.mark.parametrize(
    "text", ["The followup loop now refreshes the ledger.", "Updates the followup loop's ledger tick."]
)
def test_naming_the_existing_followup_loop_is_not_itself_a_deferral(text: str) -> None:
    assert deferral_refusal(text) is None


@pytest.mark.usefixtures("ledger")
@pytest.mark.parametrize("text", ["A followup fixes the missing check.", "The followup loop will be wired later."])
def test_a_real_deferral_is_still_refused_even_beside_a_loop_name(text: str) -> None:
    assert deferral_refusal(text) is not None


def _called_in(function: ast.FunctionDef) -> set[str]:
    return {
        node.func.id for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def test_every_merge_request_text_check_screens_through_the_one_call() -> None:
    tree = ast.parse((SRC / "review/mr_text.py").read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    screening = {name for name, function in functions.items() if "pr_text_refusal" in _called_in(function)}
    checks = {name for name in functions if name.startswith("checked_")}

    assert _calls_of("review/mr_text.py", "pr_text_refusal") == 1
    assert screening == {"_screened"}
    assert checks == {"checked_text", "checked_title"}
    assert all("_screened" in _called_in(functions[name]) for name in checks)

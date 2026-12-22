import ast
import importlib
from pathlib import Path

from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.models.types import _TICKET_EXTRA_KEYS
from teatree.core.review.mr_text_record import WRITTEN_KEY

_RUBRIC_FAIL_CAUSES = {"abc123": {"row-1": {"cause": "no_proof", "at": "2026-11-15T00:00:00+00:00"}}}
_PR_DESCRIPTION_EDITS = [
    {
        "pr": "https://example.test/acme/app/-/merge_requests/7",
        "heads": ["abc123"],
        "digest": "d1",
        "at": "2026-11-15T00:00:00+00:00",
        "task": "",
    }
]
_E2E_BLOCKED_OUTSIDE = {"abc123": {"cause": "no_vpn", "at": "2026-11-15T00:00:00+00:00"}}


class TestTicketExtraKeysSurviveATransition(TestCase):
    """``Ticket.test()`` writes ``_extra()`` back, which drops every key ``TicketExtra`` does not declare."""

    def test_the_regrade_description_edit_and_blocked_outside_records_survive_the_test_transition(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            state=Ticket.State.CODED,
            extra={
                "rubric_fail_causes": _RUBRIC_FAIL_CAUSES,
                "pr_description_edits": _PR_DESCRIPTION_EDITS,
                "e2e_blocked_outside": _E2E_BLOCKED_OUTSIDE,
                "an_undeclared_control_key": "x",
            },
        )

        ticket.test(passed=True, schedule_followup=False)
        ticket.save()
        ticket.refresh_from_db()

        assert ticket.extra["rubric_fail_causes"] == _RUBRIC_FAIL_CAUSES
        assert ticket.extra["pr_description_edits"] == _PR_DESCRIPTION_EDITS
        assert ticket.extra["e2e_blocked_outside"] == _E2E_BLOCKED_OUTSIDE
        assert "an_undeclared_control_key" not in ticket.extra

    def test_the_merge_request_text_the_opening_reads_survives_the_test_transition(self) -> None:
        texts = {"ac/1-change": {"title": "feat: the change", "body": "Why.", "head": "abc123", "sent": "d"}}
        ticket = Ticket.objects.create(overlay="acme", state=Ticket.State.CODED, extra={WRITTEN_KEY: texts})

        ticket.test(passed=True, schedule_followup=False)
        ticket.save()
        ticket.refresh_from_db()

        assert ticket.extra[WRITTEN_KEY] == texts


_MODELS = Path(__file__).resolve().parents[3] / "src" / "teatree" / "core" / "models"


def _ticket_model_modules() -> list[Path]:
    return sorted(_MODELS.glob("ticket*.py"))


def _module_constants(tree: ast.Module) -> dict[str, str]:
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _imported_key_constants(tree: ast.Module) -> dict[str, str]:
    return {
        alias.asname or alias.name: getattr(importlib.import_module(node.module or ""), alias.name)
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name.endswith("_KEY")
    }


def _extra_subscripts(tree: ast.Module) -> list[ast.expr]:
    return [
        target.slice
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) and target.value.id == "extra"
    ]


def _written_extra_keys(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants = _module_constants(tree) | _imported_key_constants(tree)
    keys: set[str] = set()
    for key in _extra_subscripts(tree):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
        elif isinstance(key, ast.Name) and key.id in constants:
            keys.add(constants[key.id])
    return keys


class TestEveryWrittenTicketExtraKeyIsDeclared(TestCase):
    """A key a ticket model writes into ``extra`` but ``TicketExtra`` does not declare is erased on the next rewrite."""

    def test_every_key_the_ticket_models_write_is_declared(self) -> None:
        undeclared = {
            f"{path.name}:{key}"
            for path in _ticket_model_modules()
            for key in _written_extra_keys(path)
            if key not in _TICKET_EXTRA_KEYS
        }

        assert undeclared == set()

    def test_only_the_one_extra_reader_validates_and_writes_back(self) -> None:
        callers = {
            path.name
            for path in _ticket_model_modules()
            if "validated_ticket_extra(" in path.read_text(encoding="utf-8")
        }

        assert callers <= {"ticket_evidence.py"}

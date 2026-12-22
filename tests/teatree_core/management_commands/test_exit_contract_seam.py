"""Every returned refusal exits non-zero on the argv path.

#4234 enumerated 22 management-command sites that signal failure by RETURNING
it. Django's ``run_from_argv`` discards a command's return, so the process
exited 0 on a failure the command had correctly detected — and
``t3 <overlay> ship <id> && t3 <overlay> ticket clear …`` ran the second
command on a refused first, at the merge-authorisation seam.

The ``env`` group's bare-``int`` sites raise.
The rest return a structured dict an in-process caller routes on —
``CallCommandMergeKeystone.merge_clear`` reads ``merged`` / ``merged_sha`` /
``error`` / ``escalation_kind`` / ``standing_delegation_by`` off ``ticket
merge`` — so raising there would destroy the value the loop reads. They inherit
:class:`~teatree.core.management.refusal_exit.RefusalExitTyperCommand`, which
restores the exit code at the argv boundary alone.

Two guards, because either alone is weak: the AST ratchet proves no command
class *escapes* the seam, and the live cases prove the seam *fires*.
"""

import ast
import inspect
import io
import json
import textwrap
from collections.abc import Callable
from importlib import import_module
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command, get_commands
from django.test import TestCase

from teatree.core.gates.schema_guard import SelfDbMigrationError
from teatree.core.management.commands import e2e as e2e_mod
from teatree.core.management.commands import followup as followup_mod
from teatree.core.management.commands import lifecycle as lifecycle_mod
from teatree.core.management.commands import retro as retro_mod
from teatree.core.management.commands import review as review_mod
from teatree.core.management.commands import ticket as ticket_mod
from teatree.core.management.refusal_exit import REFUSAL_EXIT_CODE, RefusalExitTyperCommand
from teatree.core.models import Ticket
from tests.conformance._src_tree import SRC_DIR, parsed_modules

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

_A_SHA = "a" * 40

#: Command groups the ratchet must still find a structured refusal in. A scan
#: that stops matching would otherwise pass an empty set silently. `e2e`
#: and `lifecycle` left the set when this fork converted their returned
#: refusals to `raise SystemExit` — a shrink is the ratchet working, so the
#: anti-vacuity floor moves with it rather than pinning groups now clean.
_GROUPS_WITH_STRUCTURED_REFUSALS = frozenset({"followup", "pr", "review", "ticket"})


def _is_command_decorator(decorator: ast.expr) -> bool:
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        return target.id in {"command", "initialize"}
    return isinstance(target, ast.Attribute) and target.attr in {"command", "initialize"}


def _returns_error_dict(value: ast.expr) -> bool:
    """True for ``return {… "error": … }`` — the shape the seam keys on."""
    if not isinstance(value, ast.Dict):
        return False
    return any(
        isinstance(key, ast.Constant) and isinstance(key.value, str) and "error" in key.value.lower()
        for key in value.keys
    )


def _returns_non_zero_int(value: ast.expr) -> bool:
    """True for ``return 1`` and for any operand of a ternary, sign or boolean chain.

    Each reads as an exit code and none is one. Every composite shape needs its
    own descent: matching ``ast.Constant`` alone misses conditional and signed
    returns such as ``return -1`` /
    ``return failures and 1 or 0`` were the same blind spot in ``ast.UnaryOp`` /
    ``ast.BoolOp`` clothing. ``not`` is excluded from the sign descent because
    it yields a bool, which is never an exit code.
    """
    if isinstance(value, ast.IfExp):
        return _returns_non_zero_int(value.body) or _returns_non_zero_int(value.orelse)
    if isinstance(value, ast.BoolOp):
        return any(_returns_non_zero_int(operand) for operand in value.values)
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub | ast.UAdd):
        return _returns_non_zero_int(value.operand)
    if not (isinstance(value, ast.Constant) and isinstance(value.value, int)):
        return False
    return not isinstance(value.value, bool) and value.value != 0


def _offending_returns(klass: type, predicate: Callable[[ast.expr], bool]) -> list[str]:
    """``"<class>.<method>:<lineno>"`` for each ``@command`` return matching *predicate*."""
    try:
        source = textwrap.dedent(inspect.getsource(klass))
    except (OSError, TypeError):  # pragma: no cover — a C-implemented or REPL-defined base
        return []
    offences: list[str] = []
    for func in ast.walk(ast.parse(source)):
        if not isinstance(func, ast.FunctionDef) or not any(_is_command_decorator(d) for d in func.decorator_list):
            continue
        offences += [
            f"{klass.__name__}.{func.name}:{stmt.lineno}"
            for stmt in ast.walk(func)
            if isinstance(stmt, ast.Return) and stmt.value is not None and predicate(stmt.value)
        ]
    return offences


def _teatree_command_classes() -> dict[str, type]:
    """Every registered management command teatree itself ships, by CLI name.

    Imported directly rather than through ``load_command_class`` — that helper
    instantiates, and a helper module in the same package (``tasks_session_view``)
    deliberately exposes no ``Command``.
    """
    classes: dict[str, type] = {}
    for name, app in get_commands().items():
        if not (isinstance(app, str) and app.startswith("teatree")):
            continue
        module = import_module(f"{app}.management.commands.{name}")
        klass = getattr(module, "Command", None)
        if isinstance(klass, type) and klass.__module__.startswith("teatree"):
            classes[name] = klass
    return classes


def _offenders_across_mro(klass: type, predicate: Callable[[ast.expr], bool]) -> list[str]:
    return [offence for base in klass.__mro__ for offence in _offending_returns(base, predicate)]


_EXIT_MODULES = {"click.core", "click.exceptions", "typer", "typer._click.core", "typer._click.exceptions"}
_EXIT_PATHS = {f"{module}.Exit" for module in _EXIT_MODULES}


def _click_exit_imports(tree: ast.Module) -> list[int]:
    bindings: dict[str, str] = {}
    violations: list[int] = []
    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.partition(".")[0]
                bindings[alias.asname or root] = alias.name if alias.asname else root
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{node.module}.{alias.name}"
            if node.module in _EXIT_MODULES and any(alias.name in {"Exit", "*"} for alias in node.names):
                violations.append(node.lineno)
    for node in nodes:
        if isinstance(node, ast.Attribute) and node.attr == "Exit":
            root, _, suffix = ast.unparse(node).partition(".")
            if f"{bindings.get(root, '')}.{suffix}" in _EXIT_PATHS:
                violations.append(node.lineno)
    return violations


def test_management_code_uses_system_exit_instead_of_click_exit() -> None:
    modules = [(path, tree) for path, tree in parsed_modules(SRC_DIR) if "management" in path.parts]
    assert any(path.name == "pr.py" for path, _ in modules)
    violations = {
        str(path.relative_to(SRC_DIR)): lines for path, tree in modules if (lines := _click_exit_imports(tree))
    }
    assert violations == {}, f"Use SystemExit for management command failures: {violations}"


def test_the_exit_pin_catches_direct_imports_aliases_and_attributes() -> None:
    tree = ast.parse(
        "from typer import Exit as Refusal\n"
        "from click.exceptions import Exit\n"
        "import typer as command_cli\n"
        "raise command_cli.Exit(code=3)\n"
        "from click.core import Exit as CoreExit\n"
        "from click import exceptions as click_errors\n"
        "raise click_errors.Exit(3)\n"
        "import click.core\n"
        "raise click.core.Exit(3)\n"
    )
    assert sorted(_click_exit_imports(tree)) == [1, 2, 4, 5, 7, 9]


def test_the_exit_pin_accepts_unrelated_exit_attributes() -> None:
    tree = ast.parse(
        "import unrelated as command_cli\nfrom .click import Exit\nraise command_cli.Exit()\nraise options.Exit()\n"
    )
    assert _click_exit_imports(tree) == []


class TestNoCommandReturnsABareNonZeroInt:
    """A returned int is discarded by every call path — the only fix is to raise."""

    def test_the_whole_command_tree_is_clean(self) -> None:
        violations = {
            name: offences
            for name, klass in _teatree_command_classes().items()
            if (offences := _offenders_across_mro(klass, _returns_non_zero_int))
        }
        assert violations == {}, (
            "Management command(s) returning a non-zero int — django-typer serialises it to stdout "
            f"and exits 0. Use `self.stderr.write(...)` then `raise SystemExit(N)`: {violations}"
        )

    def test_the_detector_flags_the_shape_it_claims_to(self) -> None:
        source = textwrap.dedent(
            """
            class Probe:
                @command()
                def sub(self):
                    return 2

                @command()
                def conditional(self):
                    return 0 if ok else 1

                @command()
                def negated(self):
                    return -1

                @command()
                def chained(self):
                    return failures and 1 or 0
            """,
        )
        tree = ast.parse(source)
        returns = [node for node in ast.walk(tree) if isinstance(node, ast.Return) and node.value is not None]
        assert [_returns_non_zero_int(node.value) for node in returns if node.value] == [True] * 4
        assert not _returns_non_zero_int(ast.Constant(value=0))
        assert not _returns_non_zero_int(ast.Constant(value=True))
        assert not _returns_non_zero_int(ast.parse("0 if ok else 0", mode="eval").body)
        assert not _returns_non_zero_int(ast.parse("-0", mode="eval").body)
        assert not _returns_non_zero_int(ast.parse("failures and 0 or 0", mode="eval").body)
        assert not _returns_non_zero_int(ast.parse("not 1", mode="eval").body)


class TestEveryStructuredRefusalCarriesTheSeam:
    """A ``{"error": …}`` return is sanctioned ONLY because the seam restores the exit code."""

    def test_no_command_class_escapes_the_seam(self) -> None:
        unseamed = {
            name: klass
            for name, klass in _teatree_command_classes().items()
            if not issubclass(klass, RefusalExitTyperCommand)
        }
        uncovered = {
            name: offences
            for name, klass in unseamed.items()
            if (offences := _offenders_across_mro(klass, _returns_error_dict))
        }
        assert uncovered == {}, (
            "Management command(s) returning a structured refusal without the exit-code seam — "
            "inherit `RefusalExitTyperCommand` (see /t3:internals § Structured refusals): "
            f"{uncovered}"
        )

    def test_the_ratchet_is_not_vacuous(self) -> None:
        """The scan still finds refusals — an empty scan would pass the guard above silently."""
        covered = {
            name
            for name, klass in _teatree_command_classes().items()
            if _offenders_across_mro(klass, _returns_error_dict)
        }
        assert covered >= _GROUPS_WITH_STRUCTURED_REFUSALS, (
            f"the detector stopped seeing structured refusals in {sorted(_GROUPS_WITH_STRUCTURED_REFUSALS - covered)}"
        )

    def test_only_the_pre_push_hook_entry_point_keeps_a_soft_refusal(self) -> None:
        """A soft exemption silences the seam — ``pr ensure-pr`` is the whole list."""
        exempt = {
            name: sorted(klass.soft_refusal_commands)
            for name, klass in _teatree_command_classes().items()
            if issubclass(klass, RefusalExitTyperCommand) and klass.soft_refusal_commands
        }
        assert exempt == {"pr": ["ensure-pr"]}


class TestTicketGroupRefusalsExitNonZero(TestCase):
    """The merge-authorisation seam: every ``ticket`` refusal fails the shell."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/4234")

    @staticmethod
    def _argv(*args: str) -> None:
        ticket_mod.Command().run_from_argv(["manage.py", "ticket", *args])

    def test_transition_rejects_an_unknown_name(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("transition", "1", "no-such-transition")
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_clear_rejects_a_missing_ticket(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv(
                "clear",
                "77",
                "owner/repo",
                "--reviewed-sha",
                _A_SHA,
                "--reviewer-identity",
                "cold-reviewer",
                "--ticket-id",
                "987654",
            )
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_merge_rejects_a_missing_clear(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("merge", "987654")
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_comment_rejects_an_empty_body(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("comment", "https://example.com/issues/1")
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_create_sub_rejects_a_missing_parent(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("create-sub", "--title", "child")
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_rubric_set_rejects_absent_criteria(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("rubric-set", str(self.ticket.pk))
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_e2e_bypass_rejects_a_short_head(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv("e2e-bypass", str(self.ticket.pk), "--head-sha", "abc123")
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_the_loop_still_reads_the_merge_dict_in_process(self) -> None:
        """The seam is argv-only: ``CallCommandMergeKeystone`` reads five keys off this."""
        result = call_command("ticket", "merge", "987654")

        assert isinstance(result, dict)
        assert result["merged"] is False
        assert "not found" in str(result["error"])


class TestReviewGroupRefusalsExitNonZero(TestCase):
    """``review`` records verdicts and evidence — a refusal must not read as recorded."""

    @staticmethod
    def _argv(*args: str) -> None:
        review_mod.Command().run_from_argv(["manage.py", "review", *args])

    def test_record_rejects_malformed_findings(self) -> None:
        with pytest.raises(SystemExit) as exc:
            self._argv(
                "record",
                "77",
                "owner/repo",
                "merge_safe",
                "--reviewed-sha",
                _A_SHA,
                "--reviewer-identity",
                "cold-reviewer",
                "--findings-json",
                "{not json",
            )
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_record_evidence_rejects_a_blank_verdict(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/4235")
        with pytest.raises(SystemExit) as exc:
            self._argv(
                "record-evidence",
                str(ticket.pk),
                "--kind",
                "cold_review",
                "--reviewer",
                "cold-reviewer",
                "--verdict",
                "",
                "--head-sha",
                _A_SHA,
            )
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_lock_acquire_rejects_a_stale_schema(self) -> None:
        with (
            patch.object(review_mod, "require_current_schema", side_effect=SelfDbMigrationError("migrate first")),
            pytest.raises(SystemExit) as exc,
        ):
            self._argv("lock-acquire", "https://example.com/owner/repo/-/merge_requests/7", "--holder", "dispatcher")
        assert exc.value.code == REFUSAL_EXIT_CODE


class TestLifecycleGroupRefusalsExitNonZero(TestCase):
    """``lifecycle record-e2e-run`` gates the merge — an unrecorded run must fail loud."""

    def test_record_e2e_run_rejects_a_blank_spec(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/4237")
        with pytest.raises(SystemExit) as exc:
            lifecycle_mod.Command().run_from_argv(
                ["manage.py", "lifecycle", "record-e2e-run", str(ticket.pk), "--spec", "", "--head-sha", _A_SHA],
            )
        assert exc.value.code == REFUSAL_EXIT_CODE


class TestOverlayBackedRefusalsExitNonZero(TestCase):
    def test_e2e_trigger_ci_rejects_a_missing_config(self) -> None:
        overlay = MagicMock()
        overlay.get_e2e_config.return_value = {}
        with (
            patch.object(e2e_mod, "get_overlay", return_value=overlay),
            pytest.raises(SystemExit) as exc,
        ):
            e2e_mod.Command().run_from_argv(["manage.py", "e2e", "trigger-ci"])
        assert exc.value.code == REFUSAL_EXIT_CODE

    def test_followup_discover_mrs_rejects_a_missing_code_host(self) -> None:
        with (
            patch.object(followup_mod, "code_host_from_overlay", return_value=None),
            pytest.raises(SystemExit) as exc,
        ):
            followup_mod.Command().run_from_argv(["manage.py", "followup", "discover-mrs"])
        assert exc.value.code == REFUSAL_EXIT_CODE


class TestRetroFindingExitsNonZero(TestCase):
    """``retro finding`` returns ``json.dumps(result)``, which hides its refusal from the seam and the ratchet.

    The runtime seam sees a ``str`` rather than a ``Mapping``, and the AST ratchet sees a ``Call``
    rather than a literal ``{"error": …}``, so the command routes ``refusal_exit_code`` by hand.
    It must print the payload before it raises: a raise from inside the command method lands
    before any write, and a failure that exits 1 with both streams empty carries no reason.
    """

    _ARGV = ("finding", "--citation", "pushed without the gate", "--destination", "skills/ship/SKILL.md")

    def test_a_missing_rule_exits_non_zero_with_the_payload_on_stdout(self) -> None:
        out = io.StringIO()
        with pytest.raises(SystemExit) as exc:
            retro_mod.Command(stdout=out).run_from_argv(["manage.py", "retro", *self._ARGV])
        assert exc.value.code == REFUSAL_EXIT_CODE
        assert "rule" in str(json.loads(out.getvalue())["error"])

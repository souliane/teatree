"""Whether the instance is personal, and what a list row lists, are each answered in ``deployment_mode`` only."""

import ast
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from teatree.deployment_mode import (
    ALL_LISTED,
    MODE_SETTING,
    NONE_LISTED,
    SWITCHES,
    CommitAccount,
    DeploymentMode,
    Difference,
)
from tests.conformance._import_bindings import (
    ACCOUNT_NAMESPACE,
    ACCOUNT_SELECTOR,
    Exports,
    Reference,
    exported_imports,
    references,
    source_module,
    source_trees,
)

ROOT = Path(__file__).resolve().parents[2]
HOME = "src/teatree/deployment_mode.py"
#: The words a list row spells instead of names; a second parser compares a value with one of them.
_LIST_WORDS = frozenset({NONE_LISTED, ALL_LISTED})


def _sources() -> Iterator[tuple[str, ast.Module]]:
    yield from ((path.as_posix(), tree) for path, tree in source_trees(ROOT))


def _negated_company_checks(tree: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Call)
        and getattr(node.operand.func, "id", getattr(node.operand.func, "attr", "")) == "is_company"
    ]


def _names_of_list_words(tree: ast.Module) -> set[str]:
    return {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and node.value.value in _LIST_WORDS
        for target in node.targets
        if isinstance(target, ast.Name)
    }


_HOME_WORDS = _names_of_list_words(ast.parse((ROOT / HOME).read_text(encoding="utf-8")))


def _list_word_checks(tree: ast.Module) -> list[int]:
    """A comparison with a one-item list naming ``none`` or ``all``: the shape of a second list-row parser."""
    words = _HOME_WORDS | _names_of_list_words(tree)
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        for comparator in node.comparators
        if isinstance(comparator, ast.List)
        and len(comparator.elts) == 1
        and (
            (isinstance(item := comparator.elts[0], ast.Constant) and item.value in _LIST_WORDS)
            or getattr(item, "id", "") in words
        )
    ]


def test_is_personal_is_asked_through_deployment_mode() -> None:
    found = {
        relative: lines
        for relative, tree in _sources()
        if relative != HOME and (lines := _negated_company_checks(tree))
    }
    assert found == {}, f"ask deployment_mode.is_personal() instead of `not is_company()`: {found}"


def test_a_list_row_is_parsed_by_deployment_mode_only() -> None:
    found = {
        relative: lines for relative, tree in _sources() if relative != HOME and (lines := _list_word_checks(tree))
    }
    assert found == {}, f"parse a `none`, `all` or list row with deployment_mode.parse_listed(): {found}"


def test_a_second_parser_of_either_list_word_is_seen() -> None:
    second = ast.parse(
        f'EVERY = "{ALL_LISTED}"\ndef read(names):\n    return names == ["{NONE_LISTED}"] or names == [EVERY]\n'
    )

    assert _list_word_checks(second) == [3, 3]


_READERS = {
    *(
        f"{ACCOUNT_NAMESPACE}.{reader}"
        for reader in ("holds", "current", "describe", "is_company", "is_personal", "start_refusal")
    ),
    ACCOUNT_SELECTOR,
    "teatree.visibility.stealth",
    "teatree.personal_actions.merges_as_the_owner",
}
_NAMESPACES = {path.rpartition(".")[0] for path in _READERS}
_MODE_KINDS = {f"{ACCOUNT_NAMESPACE}.{kind.__name__}": kind.__members__ for kind in (CommitAccount, DeploymentMode)}


def _annotation(node: ast.AST) -> ast.expr | None:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.returns
    if isinstance(node, ast.arg | ast.AnnAssign):
        return node.annotation
    return None


def _enum_ask(ref: Reference, annotations: set[ast.AST]) -> tuple[str | None, bool]:
    if ref.path not in _MODE_KINDS or isinstance(ref.node, ast.alias):
        return None, False
    name = ref.path.rpartition(".")[2]
    parent = ref.parent
    if isinstance(parent, ast.comprehension) and parent.iter is ref.node:
        return f"iter({name})", False
    if isinstance(parent, ast.Attribute):
        return name, parent.attr not in _MODE_KINDS[ref.path]
    if ref.call is not None:
        return name, False
    return None, ref.node not in annotations or isinstance(parent, ast.Call)


def _mode_reads(tree: ast.Module, module: str, exports: Exports | None = None) -> tuple[Counter[str], set[int]]:
    asks = Counter(
        MODE_SETTING for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == MODE_SETTING
    )
    indirect: set[int] = set()
    annotations = {
        part for node in ast.walk(tree) if (annotation := _annotation(node)) for part in ast.walk(annotation)
    }
    for ref in references(tree, module, exports):
        if ref.path == f"{ACCOUNT_NAMESPACE}.MODE_SETTING":
            asks[MODE_SETTING] += 1
        enum_ask, indirect_enum = _enum_ask(ref, annotations)
        if enum_ask:
            asks[enum_ask] += 1
        if indirect_enum or ref.indirect_use(_READERS, _NAMESPACES):
            indirect.add(ref.node.lineno)
        if ref.path in _READERS and (call := ref.call) is not None:
            name = ref.path.rpartition(".")[2]
            if name == "holds":
                key = call.args[0] if call.args else None
                row = key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else "?"
                name = f"holds({row})"
            asks[name] += 1
    return asks, indirect


_EXISTING_ASKS = {
    "approvals/admin_merge_approval.py": "merges_as_the_owner",
    "approvals/colleague_approval.py": "merges_as_the_owner",
    "approvals/own_login_approval.py": "is_personal",
    "approvals/owner_merge_scope.py": "merges_as_the_owner",
    "boot/commit_identity_boot.py": "commit_account CommitAccount",
    "box_probe/box_probe_mode.py": "describe",
    "core/intake/ticket_start_approval.py": "stealth",
    "core/merge/bound_token.py": "merges_as_the_owner",
    "core/merge/delivered_issue_close.py": "stealth",
    # A review the factory dispatched is asked for only where no person stands behind the merge.
    "core/merge/factory_judgement.py": "merges_as_the_owner",
    "core/models/deployment_mode_record.py": "DeploymentMode DeploymentMode iter(DeploymentMode)",
    "core/push/factory_commit_identity.py": "commit_account CommitAccount",
    "core/review/mr_metadata.py": "stealth stealth stealth",
    "core/self_forge_identities.py": "DeploymentMode DeploymentMode DeploymentMode current",
    "dash/settings_readouts.py": "describe",
    "dash/views/settings.py": "describe",
    "deployment_mode_record.py": "DeploymentMode start_refusal",
    "forge_writer/venue.py": "is_personal",
    "loop/scanner_factories.py": "is_company",
    "loop/scanners/issue_intake.py": "stealth",
    "mcp/access.py": "is_company",
    "merge_gates/merge_gate_note.py": "stealth",
    "merge_gates/own_mr_merge.py": "merges_as_the_owner",
    "ops/management/commands/deployment_mode.py": "current start_refusal",
    "personal_actions.py": "is_personal",
    "pickup_window.py": "is_company",
    "quality/gate_receipt.py": "stealth",
    "seam_default/review_facet.py": "is_company",
    "smoke/mcp_access_probe.py": "is_company",
    "smoke/smoke_ticket.py": "stealth",
    "started_tickets/intake_notice.py": "stealth",
    "started_tickets/interrupted_push.py": "stealth",
    "ticket_intake/factory_instance.py": "stealth stealth stealth",
    "ticket_intake/factory_presence.py": "stealth",
    "ticket_intake/intake_refusal_notice.py": "stealth",
    "ticket_intake/standing_start.py": "holds(start_card)",
    "visibility.py": "stealth stealth",
}


def _extra_asks(asks: Counter[str], relative: str) -> Counter[str]:
    reader = relative.removeprefix("src/teatree/")
    budget = Counter(_EXISTING_ASKS.get(reader, "").split())
    budget.update(
        f"holds({row.name})" for row in SWITCHES.values() if isinstance(row, Difference) and row.reader == reader
    )
    return asks - budget


def test_existing_mode_askers_can_only_shrink() -> None:
    indirect_reads: list[str] = []
    added: dict[str, Counter[str]] = {}
    exports = exported_imports(source_trees(ROOT))
    for path, tree in source_trees(ROOT):
        relative = path.as_posix()
        asks, indirect = _mode_reads(tree, source_module(path), exports)
        indirect_reads.extend(f"{relative}:{line}" for line in sorted(indirect))
        if relative != HOME and (extra := _extra_asks(asks, relative)):
            added[relative] = extra
    assert not indirect_reads, f"use mode readers and enum members directly: {indirect_reads}"
    assert not added, f"new mode calls: {added}"


def test_unrenamed_and_module_qualified_askers_count_at_each_call_site() -> None:
    tree = ast.parse(
        "from teatree.deployment_mode import is_personal\n"
        "from teatree import visibility as v\n"
        "import teatree.deployment_mode as mode\n"
        "from .deployment_mode import is_company\n"
        "from . import personal_actions as actions\n"
        "is_company(), actions.merges_as_the_owner()\n"
        "is_personal(), is_personal(), v.stealth(), mode.current() == mode.DeploymentMode.PERSONAL"
    )
    asks, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == set()
    assert asks == {
        "is_personal": 2,
        "stealth": 1,
        "current": 1,
        "DeploymentMode": 1,
        "is_company": 1,
        "merges_as_the_owner": 1,
    }


@pytest.mark.parametrize(
    "row", [row for row in SWITCHES.values() if isinstance(row, Difference)], ids=lambda row: row.name
)
def test_every_declared_difference_is_asked_by_its_reader(row: Difference) -> None:
    path = Path("teatree") / row.reader
    tree = ast.parse((ROOT / "src" / path).read_text(encoding="utf-8"))
    asks, _ = _mode_reads(tree, source_module(path))
    assert asks[f"holds({row.name})"] >= 1


@pytest.mark.parametrize(("calls", "extra"), [(1, {}), (2, {}), (3, {"stealth": 1})])
def test_local_visibility_calls_can_shrink_and_a_third_exceeds_the_budget(calls: int, extra: dict[str, int]) -> None:
    tree = ast.parse(
        "def stealth(): pass\ndef another_reader():\n    from elsewhere import stealth\n" + "stealth()\n" * calls
    )
    asks, indirect = _mode_reads(tree, "teatree.visibility")
    assert indirect == set()
    assert _extra_asks(asks, "src/teatree/visibility.py") == extra


@pytest.mark.parametrize(
    ("reader", "calls"),
    [("example.py", 1), ("deployment_mode_record.py", 2), ("ops/management/commands/deployment_mode.py", 2)],
)
def test_an_additional_start_refusal_call_exceeds_the_mode_budget(reader: str, calls: int) -> None:
    relative = Path("src/teatree") / reader
    tree = ast.parse("from teatree.deployment_mode import start_refusal\n" + "start_refusal(recorded)\n" * calls)

    asks, indirect = _mode_reads(tree, source_module(relative))

    assert indirect == set()
    assert _extra_asks(asks, relative.as_posix()) == {"start_refusal": 1}


def test_a_sibling_import_cannot_hide_a_renamed_reader() -> None:
    tree = ast.parse(
        "def first():\n"
        "    from teatree.deployment_mode import is_personal as read\n"
        "    def nested(): return read()\n"
        "    return nested()\n"
        "def second():\n"
        "    from pathlib import Path as read\n"
        "    return read()"
    )
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == {2}


def test_a_new_account_kind_comparison_exceeds_the_new_readers_budget() -> None:
    tree = ast.parse(
        "from teatree.deployment_mode import CommitAccount, commit_account\n"
        "if commit_account() is CommitAccount.PERSON: pass"
    )
    asks, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == set()
    assert _extra_asks(asks, "src/teatree/example.py") == {"commit_account": 1, "CommitAccount": 1}


@pytest.mark.parametrize(("enum", "member"), [("CommitAccount", "PERSON"), ("DeploymentMode", "PERSONAL")])
def test_enum_classes_cannot_be_assigned_to_an_alias(enum: str, member: str) -> None:
    tree = ast.parse(f"from teatree.deployment_mode import {enum}\nKind = {enum}\nvalue = Kind.{member}")
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == {2}


def test_a_star_import_of_mode_askers_is_seen() -> None:
    tree = ast.parse("from teatree.deployment_mode import *\nis_company()")
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == {1}


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        pytest.param("    predicate = mode.is_personal\n    predicate()", {3}, id="assigned-alias"),
        pytest.param("    consume(mode.is_personal)", {3}, id="argument"),
        pytest.param("    (predicate := mode.is_personal)()", {3}, id="call-through-assignment"),
        pytest.param(
            "    if condition:\n"
            "        from .deployment_mode import is_personal as predicate\n"
            "    else:\n"
            "        from elsewhere import fallback as predicate\n"
            "    predicate()",
            {4},
            id="conditional-import",
        ),
        pytest.param(
            "    try:\n"
            "        from .deployment_mode import is_personal as predicate\n"
            "    except ImportError:\n"
            "        from .deployment_mode import is_company as predicate\n"
            "    predicate()",
            {4, 6},
            id="import-fallback",
        ),
        pytest.param(
            "    predicate = mode.is_personal\n"
            "    def nested(): return predicate()\n"
            "    result = nested()\n"
            "    predicate = fallback\n"
            "    return result",
            {3},
            id="closure-called-before-rebind",
        ),
    ],
)
def test_indirect_mode_reads_report_the_reference_line(body: str, lines: set[int]) -> None:
    tree = ast.parse(f"from . import deployment_mode as mode\ndef read(condition, fallback):\n{body}")
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == lines


def test_a_nested_reader_reports_the_value_before_the_call() -> None:
    tree = ast.parse(
        "def outer():\n"
        "    def read(condition):\n"
        "        chosen: object = first if condition else second\n"
        "        return (predicate := chosen)()\n"
        "    from .deployment_mode import is_personal\n"
        "    first = second = is_personal\n"
        "    return read"
    )
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == {6}


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        pytest.param(
            "def configure():\n"
            "    global predicate\n"
            "    from teatree.deployment_mode import is_personal as predicate\n"
            "configure()\npredicate()",
            {3, 4},
            id="global-import",
        ),
        pytest.param(
            "def outer(fallback):\n"
            "    predicate = fallback\n"
            "    def configure():\n"
            "        nonlocal predicate\n"
            "        from teatree.deployment_mode import is_personal as predicate\n"
            "    configure()\n    return predicate()",
            {5, 6},
            id="nonlocal-import",
        ),
        pytest.param("predicate, enabled = is_personal, True\npredicate()", {2}, id="unpacking"),
        pytest.param("def read(predicate=is_personal):\n    return predicate()", {2}, id="argument-default"),
        pytest.param("class Reader:\n    predicate = is_personal\nReader.predicate()", {3}, id="class-alias"),
        pytest.param("def read():\n    global is_personal\n    return is_personal()", {3}, id="global-reader"),
        pytest.param(
            "import teatree.deployment_mode\npackage = teatree\npackage.deployment_mode.is_personal()",
            {3},
            id="package-alias",
        ),
    ],
)
def test_new_mode_reader_is_seen_through_an_alias(source: str, lines: set[int]) -> None:
    tree = ast.parse(f"from teatree.deployment_mode import is_personal\n{source}")
    _, indirect = _mode_reads(tree, "teatree.example")
    assert indirect == lines


@pytest.mark.parametrize("selector", ["CommitAccount.for_instance", "commit_account"])
def test_repeated_calls_through_an_account_selector_alias_are_refused(selector: str) -> None:
    tree = ast.parse(
        "from teatree.deployment_mode import CommitAccount, commit_account\n"
        f"read = {selector}\n"
        "commit_account(), read(), read()"
    )
    relative = "src/teatree/core/push/factory_commit_identity.py"
    asks, indirect = _mode_reads(tree, source_module(Path(relative)))
    assert not _extra_asks(asks, relative)
    assert indirect == {2}

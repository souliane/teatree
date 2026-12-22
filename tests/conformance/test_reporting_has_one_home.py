"""Alerting and reporting have one home: ``core/factory/report.py`` owns the Sentry import, the table and ``report``."""

import ast
import inspect
from pathlib import Path

from teatree.core.factory import report as reporting
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.self_improve_firing import SelfImproveFiring
from tests.conformance._src_tree import iter_all_parsed_modules, parsed_file

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src"
HOME = SRC / "teatree/core/factory/report.py"
LEVEL_NAMES = frozenset({"level", "severity"})
LIMITER_NAMES = frozenset({"HOURLY", "DAILY"})


def _imports_sentry(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "sentry_sdk" for alias in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "sentry_sdk":
            return True
    return False


def _is_report_call(node: ast.Call) -> bool:
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "report") or (
        isinstance(func, ast.Attribute) and func.attr == "report" and isinstance(func.value, ast.Name)
    )


def _calls_report_with_a_level(tree: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _is_report_call(node)
        and any(keyword.arg in LEVEL_NAMES for keyword in node.keywords)
    ]


def _parsed(root: Path) -> list[tuple[Path, ast.AST]]:
    return list(iter_all_parsed_modules(root))


def test_no_module_but_the_reporting_home_imports_sentry() -> None:
    found = [str(path.relative_to(SRC)) for path, tree in _parsed(SRC) if path != HOME and _imports_sentry(tree)]

    assert found == []


def test_the_severity_table_is_total_over_every_failure_kind_and_report_kind() -> None:
    kinds = {str(kind) for kind in (*FailureKind, *reporting.ReportKind)}

    assert set(reporting.SEVERITY_OF) == kinds
    assert set(reporting.SEVERITY_OF.values()) <= set(reporting.Severity)


def test_only_the_reporting_home_defines_severity() -> None:
    definitions = [
        path
        for path, tree in _parsed(SRC)
        if "migrations" not in path.parts
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name.endswith("Severity")
    ]

    assert definitions == [HOME]


def test_forge_pr_checks_use_one_notice_producer() -> None:
    probe = SRC / "teatree/core/forge_pr_probe.py"
    kinds = {"FORGE_PR_UNREADABLE", "FORGE_PR_AUTHORING_UNAVAILABLE"}
    consumers: dict[str, set[Path]] = {kind: set() for kind in kinds}
    for path, tree in _parsed(SRC):
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in kinds:
                consumers[node.attr].add(path)

    assert consumers == {kind: {HOME, probe} for kind in kinds}


def test_telemetry_boundaries_do_not_redeclare_finding_levels() -> None:
    levels = {severity.value for severity in reporting.Severity} | {"warn"}
    paths = [SRC / f"teatree/core/telemetry/{filename}.py" for filename in ("admission", "admission_schema")]
    found = [
        (path.name, node.lineno)
        for path in paths
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Set)
        and len([item for item in node.elts if isinstance(item, ast.Constant) and item.value in levels]) > 1
    ]

    assert found == []


def test_both_finding_models_offer_the_reporting_scale() -> None:
    severities = set(reporting.Severity)

    assert severities == {key for key, _label in KnownIssue._meta.get_field("severity").flatchoices}
    assert severities == {key for key, _label in SelfImproveFiring._meta.get_field("severity").flatchoices}


def test_no_caller_of_report_passes_a_level() -> None:
    found = {
        str(path.relative_to(SRC)): lines
        for path, tree in _parsed(SRC)
        if path != HOME and (lines := _calls_report_with_a_level(tree))
    }

    assert found == {}
    assert not LEVEL_NAMES & set(inspect.signature(reporting.report).parameters)


def _defines_an_hourly_limiter(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "report_problem":
            return True
        # A limiter is a period; a str member such as ``EditScope.DAILY = "daily"`` names a scope, not one.
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id in LIMITER_NAMES for t in node.targets)
            and not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str))
        ):
            return True
    return False


def test_no_module_but_the_reporting_home_defines_an_hourly_limiter() -> None:
    found = [
        str(path.relative_to(SRC)) for path, tree in _parsed(SRC) if path != HOME and _defines_an_hourly_limiter(tree)
    ]

    assert found == []


def test_the_scan_sees_a_second_limiter(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("HOURLY = 3600.0\n")

    assert _defines_an_hourly_limiter(ast.parse(planted.read_text(encoding="utf-8")))


def test_the_scan_sees_a_limiter_inside_a_class_but_not_a_named_scope() -> None:
    assert _defines_an_hourly_limiter(ast.parse("class Limits:\n    DAILY = 86400\n"))
    assert not _defines_an_hourly_limiter(ast.parse("class Scope(StrEnum):\n    DAILY = 'daily'\n"))


def test_the_scan_sees_a_sentry_import_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("import sentry_sdk\nfrom sentry_sdk.integrations.django import DjangoIntegration\n")

    assert _imports_sentry(ast.parse(planted.read_text(encoding="utf-8")))


def test_the_scan_sees_a_level_passed_to_report(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text("report(kind, severity='critical')\nreporting.report(kind, level='error')\nreport(kind)\n")

    assert _calls_report_with_a_level(ast.parse(planted.read_text(encoding="utf-8"))) == [1, 2]

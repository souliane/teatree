"""A project database is built in one place: the importer, configured from the declared row in one module."""

import ast
import sys
from pathlib import Path

import pytest

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

CONFIGURED_IN = {"config/declared_database.py"}
RUN_FROM = {"utils/django_db/snapshot_warmer.py", "utils/django_db/importer.py"}
ENTERED_FROM = {"seam_default/database_facet.py"}
RESTORED_FROM = {"utils/django_db/importer.py", "agent_sandbox/slot_tests.py"}
OWN_SETTINGS_HOME = "utils/env.py"
SETTINGS_MODULE = "DJANGO_SETTINGS_MODULE"


def _called_names(tree: ast.Module) -> set[str]:
    aliases = {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }
    aliases |= {
        target.id: getattr(node.value, "id", getattr(node.value, "attr", ""))
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute))
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    called = {
        getattr(node.func, "id", getattr(node.func, "attr", ""))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    return {aliases.get(name, name) for name in called}


def _calling(name: str) -> set[str]:
    root = sys.modules[__name__].SRC_DIR
    return {
        path.relative_to(root).as_posix() for path in python_files(root) if name in _called_names(parsed_file(path))
    }


def _naming_the_settings_module(node: ast.AST, carriers: set[str]) -> bool:
    return any(
        (isinstance(part, ast.Constant) and part.value == SETTINGS_MODULE)
        or (isinstance(part, ast.Name) and part.id in carriers)
        for part in ast.walk(node)
    )


def _collecting_the_settings_module(node: ast.AST, carriers: set[str]) -> bool:
    return any(
        (
            isinstance(part, (ast.Set, ast.List, ast.Tuple))
            and any(isinstance(element, ast.Constant) and element.value == SETTINGS_MODULE for element in part.elts)
        )
        or (isinstance(part, ast.Name) and part.id in carriers)
        for part in ast.walk(node)
    )


def _carriers(tree: ast.Module) -> set[str]:
    """The names bound to a collection holding the settings module, or derived from one, or returning one."""
    carriers: set[str] = set()
    while True:
        found = set(carriers)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if _collecting_the_settings_module(node.value, carriers):
                    found |= {target.id for target in targets if isinstance(target, ast.Name)}
            elif isinstance(node, (ast.For, ast.comprehension)) and isinstance(node.target, ast.Name):
                found |= {node.target.id} if _collecting_the_settings_module(node.iter, carriers) else set()
            elif isinstance(node, ast.FunctionDef) and any(
                isinstance(returned, ast.Return)
                and returned.value is not None
                and _collecting_the_settings_module(returned.value, carriers)
                for returned in ast.walk(node)
            ):
                found.add(node.name)
        if found == carriers:
            return carriers
        carriers = found


def _filtering_out_the_settings_module(tree: ast.Module) -> bool:
    carriers = _carriers(tree)
    removing = (ast.NotEq, ast.NotIn, ast.IsNot)
    for node in ast.walk(tree):
        if isinstance(node, ast.comprehension) and any(
            isinstance(compared, ast.Compare)
            and any(isinstance(op, removing) for op in compared.ops)
            and _naming_the_settings_module(compared, carriers)
            for condition in node.ifs
            for compared in ast.walk(condition)
        ):
            return True
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "pop"
            and node.args
            and _naming_the_settings_module(node.args[0], carriers)
        ):
            return True
        if isinstance(node, ast.Delete) and any(
            isinstance(target, ast.Subscript) and _naming_the_settings_module(target.slice, carriers)
            for target in node.targets
        ):
            return True
    return False


def test_the_importer_is_configured_from_the_declared_row_only() -> None:
    assert _calling("DjangoDbImportConfig") == CONFIGURED_IN


def test_the_importer_is_the_only_flow_that_builds_a_project_database() -> None:
    assert _calling("DjangoDbImporter") == RUN_FROM


def test_the_declared_row_is_the_only_caller_of_the_import() -> None:
    assert _calling("django_db_import") == ENTERED_FROM


def test_a_dump_is_restored_by_the_importer_and_the_run_pod_reference_only() -> None:
    assert _calling("db_restore") == RESTORED_FROM


def test_a_call_under_an_imported_alias_is_still_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "rogue.py").write_text(
        "from teatree.utils.django_db import django_db_import as build\n"
        "from teatree.utils.django_db import DjangoDbImportConfig as Cfg\n"
        "def rogue():\n    return build(Cfg(ref_db_name='r', ticket_db_name='t', main_repo_path='/x'))\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "SRC_DIR", tmp_path)

    assert _calling("django_db_import") == {"rogue.py"}
    assert _calling("DjangoDbImportConfig") == {"rogue.py"}


@pytest.mark.parametrize(
    "planted",
    [
        pytest.param("from teatree.utils.django_db import django_db_import as build\nbuild(c)\n", id="import-alias"),
        pytest.param("import teatree.utils.django_db as d\nd.django_db_import(c)\n", id="module-alias"),
        pytest.param("from teatree.utils import django_db\ndjango_db.django_db_import(c)\n", id="module-attribute"),
        pytest.param(
            "from teatree.utils.django_db import django_db_import\nbuild = django_db_import\nbuild(c)\n", id="rebound"
        ),
        pytest.param(
            "from teatree.utils import django_db\nbuild = django_db.django_db_import\nbuild(c)\n",
            id="rebound-attribute",
        ),
    ],
)
def test_a_call_under_another_name_is_still_seen(planted: str) -> None:
    assert "django_db_import" in _called_names(ast.parse(planted))


@pytest.mark.parametrize(
    "planted",
    [
        pytest.param('env = {k: v for k, v in source.items() if k != "DJANGO_SETTINGS_MODULE"}\n', id="comprehension"),
        pytest.param('env = dict(source)\nenv.pop("DJANGO_SETTINGS_MODULE", None)\n', id="pop"),
        pytest.param('env = dict(source)\ndel env["DJANGO_SETTINGS_MODULE"]\n', id="del"),
        pytest.param(
            'STRIP = frozenset({"DJANGO_SETTINGS_MODULE"})\n'
            "env = {k: v for k, v in source.items() if k not in STRIP}\n",
            id="named-set",
        ),
        pytest.param(
            'env = dict(source)\nfor key in ("T3_DATA_DIR", "DJANGO_SETTINGS_MODULE"):\n    env.pop(key, None)\n',
            id="loop",
        ),
        pytest.param(
            'STATE = frozenset({"PYTEST_CURRENT_TEST", "DJANGO_SETTINGS_MODULE"})\n'
            "def dropped(keep):\n    return STATE - set(keep)\n"
            "def child(keep):\n    gone = dropped(keep)\n"
            "    return {k: v for k, v in source.items() if k not in gone}\n",
            id="named-set-through-a-function",
        ),
    ],
)
def test_a_planted_strip_of_the_settings_module_is_seen(planted: str) -> None:
    assert _filtering_out_the_settings_module(ast.parse(planted))


@pytest.mark.parametrize(
    "planted",
    [
        pytest.param('env = {**source, "DJANGO_SETTINGS_MODULE": "app.settings"}\n', id="set"),
        pytest.param(
            'KEPT = frozenset({"DJANGO_SETTINGS_MODULE"})\nenv = {k: v for k, v in source.items() if k in KEPT}\n',
            id="kept",
        ),
    ],
)
def test_setting_or_keeping_the_settings_module_is_no_strip(planted: str) -> None:
    assert not _filtering_out_the_settings_module(ast.parse(planted))


def test_a_child_that_picks_its_own_settings_gets_its_environment_from_one_place() -> None:
    filtering = {
        path.relative_to(SRC_DIR).as_posix()
        for path in python_files(SRC_DIR)
        if _filtering_out_the_settings_module(parsed_file(path))
    }

    assert filtering == {OWN_SETTINGS_HOME}
    assert _calling("own_settings_environment") >= {
        "utils/django_db/importer.py",
        "seam_default/database_facet.py",
        "agent_sandbox/slot_tests.py",
        "cli/overlay.py",
        "visual_qa_server.py",
        "quality/pytest_resource_contract.py",
    }


def test_the_variant_aliases_are_read_in_the_row_only() -> None:
    reading = {
        path.relative_to(SRC_DIR).as_posix()
        for path in python_files(SRC_DIR)
        if any(
            isinstance(node, ast.Attribute) and node.attr == "variant_aliases" for node in ast.walk(parsed_file(path))
        )
    }

    assert reading == {"config/repos_row.py"}

"""The labels and board section of the dashboard page lists every forge label the code names and every board column."""

import ast
import importlib
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import teatree
from teatree.dash.selectors import COLUMN_GROUPS, HIDDEN_STATES
from teatree.forge_writes.policy import label_refusal
from teatree.forge_writes.request import classify
from teatree.seam_default.overlay_settings import FORGE_WRITE_LABEL_ALLOWLIST
from tests.conformance._src_tree import python_files

SRC = Path(teatree.__file__).parent
PAGE = Path(__file__).resolve().parents[2] / "docs" / "dashboard.md"
_LABEL_NAME = re.compile(r"(?:^|_)LABELS?$|^LABEL_")
_FORGE_LABEL_SHAPE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?:::[a-z0-9-]*)?")
_LABEL_SETTING = re.compile(r"_labels?$")
_LABEL_WRITERS = frozenset({"label_issue", "label_own_issue", "edit_issue_labels"})
_ISSUE_EDIT = classify("PUT", "projects/group%2Fproject/issues/5")
#: Label-named constants that are not forge labels: setting scopes, a dashboard chip and infrastructure labels.
NOT_FORGE_LABELS = frozenset(
    {
        "config/override_reader.py:GLOBAL_SCOPE_LABEL",
        "config/override_reader.py:OVERLAY_SCOPE_LABEL",
        "core/review/severity_words.py:BLOCKER_LABELS",
        "dash/loop_labels.py:COLLEAGUE_FACING_LABEL",
        "deploy_layout.py:API_SERVER_LABEL",
        "mcp/serve_lifecycle.py:_CONTAINER_LAUNCH_LABEL",
        "secret_store/secret_registry.py:CORE_FIXED_LABELS",
    }
)


def _section() -> str:
    text = PAGE.read_text(encoding="utf-8")
    start = text.index("## Labels and board columns")
    return text[start : text.index("\n## ", start + 1)]


def _label_constant_names(tree: ast.Module) -> list[str]:
    targets = [
        node.targets[0] if isinstance(node, ast.Assign) else node.target
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
    ]
    return [target.id for target in targets if isinstance(target, ast.Name) and _LABEL_NAME.search(target.id)]


def forge_labels_named_in(package_root: Path, package: str) -> dict[str, str]:
    named: dict[str, str] = {}
    for path in python_files(package_root):
        rel = path.relative_to(package_root).as_posix()
        names = _label_constant_names(ast.parse(path.read_text(encoding="utf-8")))
        if not names:
            continue
        module = importlib.import_module(".".join((package, *path.relative_to(package_root).with_suffix("").parts)))
        for name in names:
            value = getattr(module, name)
            values = (
                (value,)
                if isinstance(value, str)
                else value
                if isinstance(value, tuple | list | frozenset | set)
                else ()
            )
            for label in values:
                if isinstance(label, str) and _FORGE_LABEL_SHAPE.fullmatch(label):
                    named[f"{rel}:{name}"] = label
    return named


def label_settings(toml_text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}

    def walk(table: dict[str, Any]) -> None:
        for key, value in table.items():
            if isinstance(value, dict):
                walk(value)
            elif _LABEL_SETTING.search(key):
                found[key] = [label for label in ([value] if isinstance(value, str) else map(str, value)) if label]

    walk(tomllib.loads(toml_text))
    return found


def _calls_labels(node: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and (getattr(call.func, "id", "") or getattr(call.func, "attr", "")).endswith("labels")
        for call in ast.walk(node)
    )


def literal_labels_in(package_root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in python_files(package_root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant)):
                continue
            if isinstance(node.left.value, str) and any(_calls_labels(side) for side in node.comparators):
                found[f"{path.relative_to(package_root).as_posix()}:{node.lineno}"] = node.left.value
    return found


def _added_names(node: ast.Call) -> list[ast.expr]:
    name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
    added = next((keyword.value for keyword in node.keywords if keyword.arg == "add"), None)
    return list(added.elts) if name in _LABEL_WRITERS and isinstance(added, ast.Tuple | ast.List) else []


def written_labels_in(package_root: Path, package: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in python_files(package_root):
        rel = path.relative_to(package_root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not (names := _added_names(node)):
                continue
            module = importlib.import_module(".".join((package, *rel.with_suffix("").parts)))
            for element in names:
                label = element.value if isinstance(element, ast.Constant) else getattr(module, ast.unparse(element))
                found.append((f"{rel.as_posix()}:{node.lineno}", str(label)))
    return found


def _written_column(section: str) -> dict[str, bool]:
    rows = [line.split("|") for line in section.split("| Group |", 1)[0].splitlines() if line.startswith("| `")]
    return {row[1].strip().strip("`").replace("<name>", "*"): row[2].strip() == "yes" for row in rows}


def _allowed(label: str) -> bool:
    return label_refusal(_ISSUE_EDIT, {"add_labels": [label]}, FORGE_WRITE_LABEL_ALLOWLIST) == ""


def _listed(label: str, section: str) -> bool:
    shown = label.replace("*", "<name>") if label.endswith("*") else label
    shown = f"{shown}<name>" if shown.endswith("::") else shown
    return f"`{shown}`" in section


def test_every_label_a_write_may_carry_is_listed() -> None:
    section = _section()
    assert [label for label in FORGE_WRITE_LABEL_ALLOWLIST if not _listed(label, section)] == []


def test_every_forge_label_the_code_names_is_listed() -> None:
    section = _section()
    named = forge_labels_named_in(SRC, "teatree")
    unlisted = {
        home: label for home, label in named.items() if home not in NOT_FORGE_LABELS and not _listed(label, section)
    }

    assert unlisted == {}
    constants = {
        f"{path.relative_to(SRC).as_posix()}:{name}"
        for path in python_files(SRC)
        for name in _label_constant_names(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert constants >= NOT_FORGE_LABELS, "an exemption names a constant that no longer exists"


def test_every_label_setting_and_its_default_is_listed() -> None:
    section = _section()
    settings = label_settings((SRC / "config" / "defaults.toml").read_text(encoding="utf-8"))

    assert settings, "no label setting found: the scan no longer reads the shipped defaults"
    assert [key for key in settings if f"`{key}`" not in section] == []
    assert [label for labels in settings.values() for label in labels if not _listed(label, section)] == []


def test_every_label_the_code_compares_by_its_literal_name_is_listed() -> None:
    section = _section()

    assert {home: label for home, label in literal_labels_in(SRC).items() if not _listed(label, section)} == {}


def test_a_label_the_code_writes_passes_the_shipped_allowlist_and_is_marked_written() -> None:
    written = _written_column(_section())
    adds = written_labels_in(SRC, "teatree")

    assert adds, "no label write found: the scan no longer sees the writers"
    assert [(home, label) for home, label in adds if not _allowed(label)] == []
    assert [(home, label) for home, label in adds if not written.get(label)] == []
    assert sorted(label for label, is_written in written.items() if is_written and not _allowed(label)) == []
    assert sorted(label for label in FORGE_WRITE_LABEL_ALLOWLIST if not written.get(label)) == []


def test_every_board_column_is_listed_under_its_group() -> None:
    section = _section()
    rows = {line.split("|")[1].strip(): line for line in section.splitlines() if line.startswith("| ")}
    for group, states in COLUMN_GROUPS:
        assert [state for state in states if f"`{state}`" not in rows[group]] == []
    assert [state for state in HIDDEN_STATES if f"`{state}`" not in rows["Hidden behind the board's toggle"]] == []


def test_a_label_the_page_does_not_list_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "planted_labels"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "intake.py").write_text('URGENT_LABEL = "factory-urgent"\nPROMPT_LABEL = "THREAD MESSAGE"\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "planted_labels", raising=False)

    named = forge_labels_named_in(package, "planted_labels")

    assert named == {"intake.py:URGENT_LABEL": "factory-urgent"}
    assert not _listed("factory-urgent", _section())


def test_a_setting_a_literal_and_a_write_the_page_does_not_list_are_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "planted_sources"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "triage.py").write_text(
        'HOLD_LABEL = "on-ice"\n'
        "def held(issue):\n"
        '    return "frozen" in {label.casefold() for label in payload_labels(issue)}\n'
        "def hold(host):\n"
        '    label_issue(host=host, add=(HOLD_LABEL, "thawed"))\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "planted_sources", raising=False)
    monkeypatch.delitem(sys.modules, "planted_sources.triage", raising=False)

    assert label_settings('[intake]\nhold_label = "on-ice"\nskip_labels = ["a", "b"]\nname = "x"\n') == {
        "hold_label": ["on-ice"],
        "skip_labels": ["a", "b"],
    }
    assert literal_labels_in(package) == {"triage.py:3": "frozen"}
    assert written_labels_in(package, "planted_sources") == [("triage.py:5", "on-ice"), ("triage.py:5", "thawed")]
    assert not _allowed("on-ice")
    assert not _listed("frozen", _section())

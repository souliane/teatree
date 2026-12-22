"""Every factory name a forge shows is spelled in ``visibility.py`` alone, so stealth decides it in one place."""

import ast
import re
from collections.abc import Callable, Iterable
from pathlib import Path

from teatree import visibility
from teatree.seam_default.overlay_settings import FORGE_WRITE_LABEL_ALLOWLIST
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

HOME = "visibility.py"
#: The hidden markers a stealth note still carries; each must be written through ``visibility.marker``.
MARKERS = ("e2e", "bdd", "hygiene", "dream-gap-fold-end", "nit-pr", "nit-point", "review-verdict", "self-review")
TRACES = (
    visibility.LABEL_SCOPE,
    visibility.SMOKE_LABEL,
    "<!-- t3-",
    "<!-- teatree-",
    "<!-- factory-",
    *(f"{tool}-{name}" for tool in ("t3", "teatree") for name in MARKERS),
)
_NAMES_THE_FACTORY = re.compile(r"(?<![a-z])(factory|t3|teatree)(?![a-z])", re.IGNORECASE)
#: A branch name in a text: at its start, after a ref path, or quoted; never a deploy path such as ``/opt/factory/``.
BRANCH = visibility.mode_branch_prefix()
BRANCH_SPELLINGS = (f"heads/{BRANCH}", f"`{BRANCH}", f"({BRANCH}")
#: The smoke test's own markers: stealth files a smoke issue only where no colleague sees it.
#: The secret store's own entry names, which no colleague sees, and the markers of notes stealth never writes.
EXEMPT = (
    "smoke/",
    "secret_store/secret_registry.py",
    "quality/gate_receipt.py",
    "forge_client/gitlab_merge_request.py",
    "ticket_intake/intake_refusal_notice.py",
)


def _copies(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        module = path.relative_to(root).as_posix()
        if module == HOME or module.startswith(EXEMPT):
            continue
        texts = (
            node
            for node in ast.walk(parsed_file(path))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        )
        for node in texts:
            found += [f"{module}:{node.lineno} {trace}" for trace in TRACES if trace in node.value]
            if node.value.startswith(BRANCH) or any(spelling in node.value for spelling in BRANCH_SPELLINGS):
                found.append(f"{module}:{node.lineno} {BRANCH}")
    return found


def test_every_factory_name_a_forge_shows_is_spelled_only_in_the_home() -> None:
    assert _copies(SRC_DIR) == []


def _factory_labels(allowlist: Iterable[str]) -> list[str]:
    return [label for label in allowlist if _NAMES_THE_FACTORY.search(label)]


def test_every_factory_label_a_write_may_carry_is_scoped_or_the_smoke_label() -> None:
    assert _factory_labels(FORGE_WRITE_LABEL_ALLOWLIST) == [f"{visibility.LABEL_SCOPE}*", visibility.SMOKE_LABEL]


def test_the_label_scan_sees_a_factory_label_spelled_outside_the_home() -> None:
    assert _factory_labels(["needs-info", "t3-human-only", "Factory-parked", "enforcement-gap"]) == [
        "t3-human-only",
        "Factory-parked",
    ]


def _modules_with(predicate: Callable[[ast.AST], bool], root: Path = SRC_DIR) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if any(predicate(node) for node in ast.walk(parsed_file(path)))
    )


def _installs_reader(node: ast.AST) -> bool:
    called = (getattr(node.func, "id", ""), getattr(node.func, "attr", "")) if isinstance(node, ast.Call) else ()
    return visibility.register_audience_reader.__name__ in called


def test_the_per_repository_stealth_decision_has_one_home_one_reader_and_one_forge_read() -> None:
    defines_stealth = _modules_with(lambda node: isinstance(node, ast.FunctionDef) and "stealth" in node.name)
    installs_reader = _modules_with(_installs_reader)
    reads_audience = _modules_with(
        lambda node: (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == "shared_with_groups"
        )
    )

    assert (defines_stealth, installs_reader, reads_audience) == (
        [HOME],
        ["backends/apps.py"],
        ["backends/gitlab/payloads.py"],
    )


def test_the_pin_sees_the_reader_installed_by_its_bare_or_its_module_qualified_name(tmp_path: Path) -> None:
    (tmp_path / "bare.py").write_text("register_audience_reader(None)\n", encoding="utf-8")
    (tmp_path / "qualified.py").write_text("visibility.register_audience_reader(None)\n", encoding="utf-8")

    assert _modules_with(_installs_reader, tmp_path) == ["bare.py", "qualified.py"]


def test_the_scan_sees_a_planted_copy_and_spares_the_home_and_deploy_paths(tmp_path: Path) -> None:
    (tmp_path / HOME).write_text(f"LABEL = {visibility.LABEL_SCOPE!r}\n", encoding="utf-8")
    (tmp_path / "planted.py").write_text(
        f"LABEL = {visibility.LABEL_SCOPE!r}\nREF = 'refs/heads/{BRANCH}'\nHOME = '/opt/{BRANCH}venv'\n",
        encoding="utf-8",
    )

    assert _copies(tmp_path) == [f"planted.py:1 {visibility.LABEL_SCOPE}", f"planted.py:2 {BRANCH}"]

"""A factory run's git identity is read, exported and enforced in one module; no other file sets one."""

import ast
import re
from pathlib import Path

import pytest

from teatree.core.push.factory_commit_identity import SETTING_KEY
from teatree.deploy_layout import DEPLOY_DIR
from teatree.deployment_mode import CommitAccount
from tests.conformance import test_deployment_mode_has_one_home as mode_pin
from tests.conformance._import_bindings import (
    ACCOUNT_NAMESPACE,
    ACCOUNT_SELECTOR,
    Exports,
    exported_imports,
    references,
    source_module,
    source_trees,
)

ROOT = Path(__file__).resolve().parents[2]
HOME = "src/teatree/core/push/factory_commit_identity.py"
NAMES_HOME = "src/teatree/core/push/identity_env_names.py"
_NAMES = re.compile(r"GIT_(?:AUTHOR|COMMITTER)_(?:NAME|EMAIL)|(?<![\w.])user\.(?:name|email)\b")
_SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".toml"}

# Every other file that spells one of the names, and why it is not a second home.
OUTSIDE_THE_FACTORY_PATH = {
    "scripts/ci/deploy_init_skill_source.py": "CI's scaffold repository for the skill source",
    "src/teatree/core/fleet/claim.py": "the identity of a fleet claim ref, never of a branch",
    "src/teatree/eval/git_fixture.py": "the eval fixture repositories",
    "src/teatree/eval/regression_corpus_fixtures.py": "the eval fixture repositories",
    "hooks/scripts/foreign_branch_push_gate.py": "reads the configured identity to judge a push",
    "src/teatree/core/cleanup/cleanup_ownership.py": "reads the configured identity to judge who owns a checkout",
    "src/teatree/core/management/commands/_workspace/helpers.py": "reads the configured identity for a report",
    "src/teatree/session_guard/git_commands.py": "names the config keys a slot's git may read",
    "src/teatree/utils/git_containment/plain_words.py": "names the settings a coordinator's git call may carry plainly",
}


def _files_naming_an_identity() -> set[str]:
    roots = [ROOT / name for name in ("src", "deploy", "scripts", "hooks")]
    paths = (
        path
        for root in roots
        for path in root.rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and (path.suffix in _SUFFIXES or path.name.startswith("Dockerfile"))
    )
    return {
        str(path.relative_to(ROOT))
        for path in paths
        if _NAMES.search(path.read_text(encoding="utf-8", errors="ignore"))
    }


def test_the_factory_identity_is_named_in_its_home_and_nowhere_else_but_the_listed_files() -> None:
    named = _files_naming_an_identity()

    assert NAMES_HOME in named
    assert named - {HOME, NAMES_HOME, *OUTSIDE_THE_FACTORY_PATH} == set()


def test_no_deployment_file_spells_the_bots_commit_address_more_than_once() -> None:
    declared = [
        path.name
        for path in (ROOT / DEPLOY_DIR).rglob("*")
        if path.is_file() and path.suffix in {".yml", ".sh", ".py"} and "@noreply.gitlab.com" in path.read_text()
    ]

    assert len(declared) <= 1


def test_every_exempted_file_exists() -> None:
    assert [path for path in OUTSIDE_THE_FACTORY_PATH if not (ROOT / path).is_file()] == []


HOME_MODULE = source_module(Path(HOME))
HOME_PACKAGE, _, HOME_NAME = HOME_MODULE.rpartition(".")
_SETTING_IMPORTS = {f"{HOME_MODULE}.SETTING_KEY", f"{HOME_MODULE}.*"}
# Every other file that reads or writes the setting, and why it is not a second reader.
WRITES_THE_SETTING = {
    "src/teatree/boot/commit_identity_boot.py": (
        "reads and parses the stored value to refuse the merge pool account, and fills it once from the factory's "
        "forge account when it is empty"
    ),
}


def _identity_reads(
    tree: ast.Module, module: str = HOME_MODULE + "_reader", exports: Exports | None = None
) -> tuple[set[int], set[int]]:
    settings = {
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Constant) and node.value == SETTING_KEY)
        or (isinstance(node, ast.Attribute) and node.attr == SETTING_KEY)
    }
    indirect: set[int] = set()
    for ref in references(tree, module, exports):
        if ref.path in _SETTING_IMPORTS or ref.namespace_as_value((HOME_MODULE,)):
            settings.add(ref.node.lineno)
        if ref.indirect_use({ACCOUNT_SELECTOR}, {ACCOUNT_NAMESPACE}):
            indirect.add(ref.node.lineno)
    return settings, indirect


def test_the_setting_is_read_by_its_home_alone_and_written_by_the_listed_files() -> None:
    naming: dict[str, list[int]] = {}
    indirect_reads: list[str] = []
    exports = exported_imports(source_trees(ROOT))
    for relative, tree in source_trees(ROOT):
        settings, indirect = _identity_reads(tree, source_module(relative), exports)
        if settings:
            naming[relative.as_posix()] = sorted(settings)
        indirect_reads.extend(f"{relative}:{line}" for line in sorted(indirect))
    expected = {HOME, *WRITES_THE_SETTING}
    unexpected = [f"{path}:{line}" for path in naming.keys() - expected for line in naming[path]]

    assert not indirect_reads, f"import commit_account by name and call it directly: {indirect_reads}"
    assert naming.keys() == expected, f"new setting readers: {unexpected}, missing readers: {expected - naming.keys()}"


@pytest.mark.parametrize(
    "second_reader",
    [
        f"declared = read_setting({SETTING_KEY!r})",
        f"declared = get_effective_settings().{SETTING_KEY}",
        f"from {HOME_MODULE} import SETTING_KEY as KEY\ndeclared = read_setting(KEY)",
        f"from {HOME_PACKAGE} import {HOME_NAME} as m\ndeclared = read_setting(m.SETTING_KEY)",
        f"from {HOME_PACKAGE} import {HOME_NAME}\ndeclared = read_setting({HOME_NAME}.SETTING_KEY)",
        f"import {HOME_MODULE} as home\ndeclared = read_setting(home.SETTING_KEY)",
        f"import {HOME_MODULE}\ndeclared = read_setting({HOME_MODULE}.SETTING_KEY)",
        f"from {HOME_MODULE} import *\ndeclared = read_setting(SETTING_KEY)",
        f"from {HOME_MODULE} import *\nfrom os import *\ndeclared = read_setting(SETTING_KEY)",
    ],
    ids=[
        "key",
        "attribute",
        "imported-name",
        "module-alias",
        "module",
        "import-as",
        "dotted-import",
        "star-import",
        "star-import-then-another",
    ],
)
def test_a_second_reader_of_the_setting_is_seen(second_reader: str) -> None:
    settings, _ = _identity_reads(ast.parse(second_reader))
    assert settings


@pytest.mark.parametrize(
    "second_reader",
    [
        f"from . import {HOME_NAME} as m\ndeclared = read_setting(m.SETTING_KEY)",
        f"from .{HOME_NAME} import SETTING_KEY\ndeclared = read_setting(SETTING_KEY)",
    ],
    ids=["relative-module", "relative-name"],
)
@pytest.mark.parametrize("beside_the_home", ["__init__.py", "fast_push.py"])
def test_a_relative_reader_beside_the_home_is_seen(second_reader: str, beside_the_home: str) -> None:
    settings, _ = _identity_reads(ast.parse(second_reader), source_module(Path(HOME).with_name(beside_the_home)))
    assert settings


@pytest.mark.parametrize(
    "other_use",
    [
        "from teatree.other import settings_home as m\ndeclared = read_setting(m.SETTING_KEY)",
        f"from {HOME_PACKAGE} import {HOME_NAME} as m\nsigner = m.own_namespace_signer()",
    ],
    ids=["another-modules-key", "another-name-of-the-home"],
)
def test_another_use_is_not_taken_for_a_reader(other_use: str) -> None:
    settings, _ = _identity_reads(ast.parse(other_use))
    assert settings == set()


def test_a_sibling_functions_import_cannot_replace_the_settings_binding() -> None:
    tree = ast.parse(
        f"def first():\n    from {HOME_MODULE} import SETTING_KEY as key\n    return key\n"
        "def second():\n    from elsewhere import key\n    return key"
    )
    settings, _ = _identity_reads(tree)
    assert 2 in settings


def test_a_conditional_module_alias_can_read_the_setting() -> None:
    tree = ast.parse(
        "def read(condition):\n"
        "    if condition:\n"
        f"        import {HOME_MODULE} as source\n"
        "    else:\n"
        "        import elsewhere as source\n"
        "    selected = source\n"
        "    return selected.SETTING_KEY"
    )
    settings, _ = _identity_reads(tree)
    assert settings == {6}


@pytest.mark.parametrize(
    ("reader", "line"),
    [
        pytest.param(
            f"try:\n    import {HOME_MODULE} as source\n"
            "except ImportError:\n    import elsewhere as source\n"
            "value = source.SETTING_KEY",
            5,
            id="import-fallback",
        ),
        pytest.param(
            "def outer(fallback):\n"
            f"    import {HOME_MODULE} as source\n"
            "    def nested(): return source.SETTING_KEY\n"
            "    result = nested()\n"
            "    source = fallback\n"
            "    return result",
            3,
            id="closure-called-before-rebind",
        ),
    ],
)
def test_a_direct_setting_read_is_seen_among_other_imports(reader: str, line: int) -> None:
    settings, _ = _identity_reads(ast.parse(reader))
    assert settings == {line}


@pytest.mark.parametrize(
    ("source", "line"),
    [
        pytest.param(
            "def configure():\n"
            "    global source\n"
            f"    import {HOME_MODULE} as source\n"
            "configure()\nvalue = source.SETTING_KEY",
            2,
            id="global-import",
        ),
        pytest.param(
            "def outer(fallback):\n"
            "    source = fallback\n"
            "    def configure():\n"
            "        nonlocal source\n"
            f"        import {HOME_MODULE} as source\n"
            "    configure()\n    return source.SETTING_KEY",
            4,
            id="nonlocal-import",
        ),
        pytest.param(
            f"import {HOME_MODULE} as home\nsource, enabled = home, True\nvalue = source.SETTING_KEY",
            2,
            id="unpacking",
        ),
        pytest.param(
            f"import {HOME_MODULE} as home\ndef read(source=home):\n    return source.SETTING_KEY",
            2,
            id="argument-default",
        ),
        pytest.param(
            f"import {HOME_MODULE} as home\nclass Reader:\n    source = home\nvalue = Reader.source.SETTING_KEY",
            3,
            id="class-alias",
        ),
        pytest.param(
            f"import {HOME_MODULE}\npackage = teatree.core.push\nvalue = package.factory_commit_identity.SETTING_KEY",
            2,
            id="package-alias",
        ),
    ],
)
def test_new_identity_reader_is_seen_through_an_alias(source: str, line: int) -> None:
    settings, _ = _identity_reads(ast.parse(source))
    assert line in settings


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        ("commit_account()", set()),
        ("choose = commit_account\ncommit_account(), choose(), choose()", {2}),
        ("from teatree.deployment_mode import commit_account as choose\nchoose()", {2}),
        ("from teatree.deployment_mode import *\ncommit_account()", {2}),
        ("from teatree import deployment_mode as mode\nchoose = mode\nchoose.commit_account()", {3}),
    ],
)
def test_identity_readers_call_commit_account_directly(body: str, lines: set[int]) -> None:
    tree = ast.parse(f"from teatree.deployment_mode import commit_account\n{body}")
    _, indirect = _identity_reads(tree)
    assert indirect == lines


def test_commit_account_is_the_public_selector() -> None:
    public = {name for name in vars(CommitAccount) if not name.startswith("_")}
    assert public == set(CommitAccount.__members__)

    home = ast.parse((ROOT / mode_pin.HOME).read_text(encoding="utf-8"))
    selector = ACCOUNT_SELECTOR.rpartition(".")[2]
    users = [
        node
        for node in home.body
        if any(isinstance(ref, ast.Name) and ref.id == CommitAccount.__name__ for ref in ast.walk(node))
    ]
    assert len(users) == 1, "commit_account owns the account-kind selection"
    (reader,) = users
    assert isinstance(reader, ast.FunctionDef)
    assert reader.name == selector


@pytest.mark.parametrize("pin", ["mode", "identity"])
@pytest.mark.parametrize(
    ("bridge", "caller"),
    [
        pytest.param(
            'from .deployment_mode import commit_account\n__all__ = ["commit_account"]',
            ("from .bridge import commit_account\ncommit_account()", 2),
            id="all",
        ),
        pytest.param(
            "from .deployment_mode import commit_account",
            ("from . import bridge\nbridge.commit_account()", 2),
            id="qualified",
        ),
        pytest.param(
            "from .deployment_mode import commit_account", ("from .bridge import *\ncommit_account()", 1), id="star"
        ),
        pytest.param(
            "",
            ("class Reader:\n    from .deployment_mode import commit_account\nReader.commit_account()", 3),
            id="class-function",
        ),
        pytest.param(
            "",
            ("class Reader:\n    from . import deployment_mode as mode\nReader.mode.commit_account()", 3),
            id="class-module",
        ),
        pytest.param(
            "class Outer:\n    class Reader:\n        from .deployment_mode import commit_account",
            ("from .bridge import Outer\nOuter.Reader.commit_account()", 2),
            id="imported-nested-class",
        ),
        pytest.param(
            "",
            (
                (
                    "def read():\n    class Reader:\n        from .deployment_mode import commit_account\n"
                    "    return Reader.commit_account()"
                ),
                4,
            ),
            id="local-class",
        ),
        pytest.param(
            "",
            (
                (
                    "class Reader:\n    from .deployment_mode import commit_account\n"
                    "Alias = Reader\nAlias.commit_account()"
                ),
                2,
            ),
            id="class-alias",
        ),
        pytest.param(
            "",
            ("class Reader:\n    from . import deployment_mode as mode\nReader().mode.commit_account()", 2),
            id="class-instance",
        ),
    ],
)
def test_an_indirect_account_selector_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin: str, bridge: str, caller: tuple[str, int]
) -> None:
    caller_source, reported_line = caller
    for relative, source in {
        HOME: f"SETTING_KEY = {SETTING_KEY!r}",
        **dict.fromkeys(WRITES_THE_SETTING, f"from {HOME_MODULE} import SETTING_KEY"),
        "src/teatree/bridge.py": bridge,
        "src/teatree/caller.py": caller_source,
    }.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    for scanned in ("hooks", "scripts"):
        (tmp_path / scanned).mkdir()

    if pin == "mode":
        monkeypatch.setattr(mode_pin, "ROOT", tmp_path)
        check = mode_pin.test_existing_mode_askers_can_only_shrink
    else:
        monkeypatch.setitem(globals(), "ROOT", tmp_path)
        check = test_the_setting_is_read_by_its_home_alone_and_written_by_the_listed_files
    with pytest.raises(AssertionError, match=rf"src/teatree/caller\.py:{reported_line}\b"):
        check()

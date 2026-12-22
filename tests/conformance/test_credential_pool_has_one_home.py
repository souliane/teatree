"""Which Anthropic accounts a dispatch may sign with, and in what order, has one home: ``PassPathSelector``."""

import ast
from pathlib import Path
from typing import TYPE_CHECKING

from tests.conformance._src_tree import parsed_file, python_files, walk_nodes

if TYPE_CHECKING:
    from collections.abc import Callable

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/credential_config.py"
POOL_KEYS = frozenset({"anthropic_oauth_pass_paths", "anthropic_api_key_pass_paths"})
STORED_ONLY_LISTS = frozenset({"scoped_paths", "configured_paths", "all_configured_paths"})
#: The inventory reports the environment variable on its own row, so it lists stored entries only.
INVENTORY = "teatree/credential_inventory.py"


def _names_the_pool(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == "LIST_SETTING")
        or (isinstance(node, ast.Constant) and node.value in POOL_KEYS)
        for node in walk_nodes(tree)
    )


def _reads_a_setting(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get_effective"
        for node in walk_nodes(tree)
    )


def _stored_list_callers(root: Path) -> list[str]:
    return [
        str(path.relative_to(root))
        for path in python_files(root)
        if str(path.relative_to(root)) != HOME
        and any(
            isinstance(node, ast.Attribute) and node.attr in STORED_ONLY_LISTS for node in walk_nodes(parsed_file(path))
        )
    ]


def _pool_readers(root: Path) -> list[str]:
    readers = []
    for path in python_files(root):
        tree = parsed_file(path)
        if _names_the_pool(tree) and _reads_a_setting(tree):
            readers.append(str(path.relative_to(root)))
    return readers


def test_only_the_selector_reads_the_account_pool_settings() -> None:
    assert _pool_readers(SRC) == [HOME]


def test_the_scan_sees_a_hand_copied_pool_read(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        "def accounts(scope):\n"
        "    setting = LIST_SETTING[TokenKind.OAUTH]\n"
        "    return ConfigSetting.objects.get_effective(setting, scope=scope)\n",
        encoding="utf-8",
    )
    (tmp_path / "literal.py").write_text(
        'paths = ConfigSetting.objects.get_effective("anthropic_oauth_pass_paths")\n', encoding="utf-8"
    )
    (tmp_path / "message_only.py").write_text(
        'REMEDY = f"add it to {LIST_SETTING[TokenKind.OAUTH]}"\n', encoding="utf-8"
    )

    assert _pool_readers(tmp_path) == ["copied.py", "literal.py"]


def test_consumers_list_accounts_through_the_pool_not_the_stored_lists() -> None:
    assert _stored_list_callers(SRC) == [INVENTORY]


def test_the_scan_sees_a_consumer_listing_stored_accounts_by_itself(tmp_path: Path) -> None:
    (tmp_path / "report.py").write_text(
        "rows = [path for _, path in PassPathSelector.scoped_paths(kind)]\n", encoding="utf-8"
    )
    (tmp_path / "pooled.py").write_text("rows = PassPathSelector.pool(kind)\n", encoding="utf-8")

    assert _stored_list_callers(tmp_path) == ["report.py"]


ROUTED_SOURCES = "_routed_sources"
ROUTED_CREDENTIAL = "_routed_credential"
READABLE_WALK = "_ReadableWalk"
READ_STEP = "first_readable"
ROUTED_RESOLVERS = frozenset(
    {"resolve_subscription_credential", "resolve_api_key_credential", "resolve_owned_credential"}
)
SOURCE_CLASSES = frozenset({"EnvSource", "PassSource"})
#: The foundation module builds the unrouted default (environment, then store) once.
SOURCE_DEFINER = "teatree/llm/credentials.py"


def _source_builders(root: Path) -> list[str]:
    """Every ``module:function`` that constructs a credential source, ``<module>`` for top-level code."""
    builders = []
    for path in python_files(root):
        tree = parsed_file(path)
        owners = {
            id(inner): node.name
            for node in walk_nodes(tree)
            if isinstance(node, ast.FunctionDef)
            for inner in ast.walk(node)
        }
        builders.extend(
            f"{path.relative_to(root)}:{owners.get(id(node), '<module>')}"
            for node in walk_nodes(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in SOURCE_CLASSES
        )
    return sorted(set(builders))


def _callers_in_home(root: Path, called: str) -> set[str]:
    tree = ast.parse((root / HOME).read_text(encoding="utf-8"))
    return {
        node.name
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef)
        and any(
            isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == called
            for call in ast.walk(node)
        )
    }


def test_a_routed_account_picks_its_source_in_one_helper() -> None:
    assert _source_builders(SRC) == [f"{HOME}:{ROUTED_SOURCES}", f"{SOURCE_DEFINER}:<module>"]


def test_both_resolvers_route_through_the_one_helper() -> None:
    assert _callers_in_home(SRC, ROUTED_CREDENTIAL) == ROUTED_RESOLVERS
    assert _callers_in_home(SRC, ROUTED_SOURCES) == {READ_STEP}
    assert _callers_in_home(SRC, READABLE_WALK) == {ROUTED_CREDENTIAL, "readable_account_available"}


def test_the_scan_sees_a_resolver_choosing_its_own_source(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        "def resolve(override):\n    return Credential(sources=(PassSource(),), pass_path_override=override)\n",
        encoding="utf-8",
    )

    assert _source_builders(tmp_path) == ["copied.py:resolve"]


HEALTH_HOME = "teatree/credential_health.py"
READINGS = "teatree/credential_readings.py"
SET_ASIDE_VERDICTS = frozenset({"unverified_exhaustion", "held_exhaustion"})
PROBES = frozenset({"read_api_key_status", "read_rate_limits"})
READING = "TokenHealthReading"
HEALTH_CLASS = "SourceHealth"
CAUSE_TO_CLASS = "source_health"
#: The stored class values no other string in the tree spells.
HEALTH_CLASS_VALUES = frozenset({"credit_exhausted", "store_unreadable", "usage_window"})
GUARDED = SET_ASIDE_VERDICTS | PROBES | {READING, HEALTH_CLASS, CAUSE_TO_CLASS}
#: ``held`` is the tenth field of the reading.
HELD_POSITION = 9
#: The two health probes, and the operator reports and checks that show a probe's own answer.
PROBE_READERS = [
    "teatree/box_probe/box_probe_model.py",
    "teatree/credential_config.py",
    "teatree/credential_recovery.py",
    "teatree/token_report.py",
    "teatree/user_secrets/token_check.py",
]
HEALTH_CLASS_READERS = [
    "teatree/agents/usage_window.py",
    "teatree/credential_config.py",
    HEALTH_HOME,
    "teatree/credential_recovery.py",
    "teatree/user_secrets/claude_relogin.py",
]
CAUSE_TO_CLASS_READERS = ["teatree/agents/key_spending.py", "teatree/agents/usage_window.py"]


def _named(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _modules_where(root: Path, matches: "Callable[[ast.AST], bool]") -> list[str]:
    return [
        str(path.relative_to(root))
        for path in python_files(root)
        if any(matches(node) for node in walk_nodes(parsed_file(path)))
    ]


def _mentions(names: frozenset[str]) -> "Callable[[ast.AST], bool]":
    """An import, a reference, an attribute access or a string spelling one of *names*."""

    def mentioned(node: ast.AST) -> bool:
        if isinstance(node, ast.alias):
            return node.name in names
        if isinstance(node, ast.Constant):
            return node.value in names
        return _named(node) in names

    return mentioned


def _imports_under_another_name(node: ast.AST) -> bool:
    if isinstance(node, ast.alias):
        return node.name in GUARDED and node.asname is not None
    return isinstance(node, ast.Assign) and _named(node.value) in GUARDED


def _sets_held(call: ast.Call) -> bool:
    return any(keyword.arg in {"held", None} for keyword in call.keywords)


def _held_reading_builders(root: Path) -> list[str]:
    """Modules setting ``held`` on a reading: built with it, or through ``replace`` in a module naming the class."""
    builders = []
    for path in python_files(root):
        tree = parsed_file(path)
        calls = [node for node in walk_nodes(tree) if isinstance(node, ast.Call)]
        built = any(
            _named(call.func) == READING and (_sets_held(call) or len(call.args) > HELD_POSITION) for call in calls
        )
        names_the_class = any(_named(node) == READING for node in walk_nodes(tree))
        replaced = names_the_class and any(_named(call.func) == "replace" and _sets_held(call) for call in calls)
        if built or replaced:
            builders.append(str(path.relative_to(root)))
    return builders


def _names_a_health_class(node: ast.AST) -> bool:
    return any(_named(inner) == HEALTH_CLASS for inner in ast.walk(node))


def _maps_to_a_health_class(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return node.value in HEALTH_CLASS_VALUES
    if isinstance(node, ast.Call):
        return _named(node.func) == HEALTH_CLASS or (_named(node.func) == "dict" and _names_a_health_class(node))
    return isinstance(node, (ast.Dict, ast.Match)) and _names_a_health_class(node)


def test_only_the_health_home_sets_a_credential_source_aside() -> None:
    assert _modules_where(SRC, _mentions(SET_ASIDE_VERDICTS)) == [HEALTH_HOME]
    assert _held_reading_builders(SRC) == [READINGS]


def test_only_the_health_home_maps_a_cause_to_a_health_class() -> None:
    assert _modules_where(SRC, _maps_to_a_health_class) == [HEALTH_HOME]
    assert _modules_where(SRC, _mentions(frozenset({HEALTH_CLASS}))) == HEALTH_CLASS_READERS
    assert _modules_where(SRC, _mentions(frozenset({CAUSE_TO_CLASS}))) == CAUSE_TO_CLASS_READERS


def test_no_new_module_reads_a_provider_probe() -> None:
    assert _modules_where(SRC, _mentions(PROBES)) == PROBE_READERS


def test_no_module_renames_a_guarded_name() -> None:
    assert _modules_where(SRC, _imports_under_another_name) == []


_VERDICT_BYPASSES = {
    "called.py": "record(path, unverified_exhaustion(resets_at=reset, weekly=False), now=now)\n",
    "through_a_module.py": "record(path, readings.held_exhaustion('invalid'), now=now)\n",
    "imported_as.py": "from teatree.credential_readings import held_exhaustion as verdict\n",
    "assigned.py": "import teatree.credential_readings as readings\nverdict = readings.held_exhaustion\n",
    "looked_up.py": "verdict = getattr(readings, 'held_exhaustion')('invalid')\n",
}
_READING_BYPASSES = {
    "keyword.py": "reading = TokenHealthReading(organization_id='', held=True)\n",
    "positional.py": "reading = TokenHealthReading('', 1.0, None, '', '', None, None, verdict, False, True)\n",
    "unpacked.py": "reading = TokenHealthReading(organization_id='', **{'held': True})\n",
    "replaced.py": "measured: TokenHealthReading\nreading = dataclasses.replace(measured, held=True)\n",
    "replaced_unpacked.py": "measured: TokenHealthReading\nreading = replace(measured, **{'held': True})\n",
}
_RENAMES = {
    "class_imported_as.py": "from teatree.core.models.anthropic_token_usage import TokenHealthReading as Reading\n",
    "class_assigned.py": "Reading = usage.TokenHealthReading\n",
    "health_imported_as.py": "from teatree.credential_health import SourceHealth as Health\n",
    "probe_imported_as.py": "from teatree.llm.rate_limits import read_api_key_status as status\n",
}
_MAP_BYPASSES = {
    "mapped.py": "HEALTH = {LimitCause.API_CREDIT: SourceHealth.CREDIT_EXHAUSTED}\n",
    "string_values.py": "HEALTH = {LimitCause.API_CREDIT: 'credit_exhausted'}\n",
    "constructed.py": "health = SourceHealth(marker)\n",
    "pairs.py": "HEALTH = dict([(LimitCause.API_CREDIT, SourceHealth.INVALID)])\n",
    "matched.py": "match cause:\n    case LimitCause.API_CREDIT:\n        health = SourceHealth.INVALID\n",
}
_PROBE_BYPASSES = {
    "probed.py": "healthy = not rate_limits.read_api_key_status(value).out_of_credits\n",
    "injected.py": "prober = AccountProber(reader=read_rate_limits, secret_reader=read)\n",
    "probe_looked_up.py": "status = getattr(rate_limits, 'read_api_key_status')(value)\n",
}
_ROUTED = {"routed.py": "set_aside(path, SourceHealth.INVALID, now=now)\nreading = TokenHealthReading('', None)\n"}


def _written(root: Path, sources: dict[str, str]) -> list[str]:
    for name, source in sources.items():
        (root / name).write_text(source, encoding="utf-8")
    return sorted(sources)


def test_the_scans_see_each_way_of_deciding_health_outside_the_home(tmp_path: Path) -> None:
    verdicts = _written(tmp_path, _VERDICT_BYPASSES)
    readings = _written(tmp_path, _READING_BYPASSES)
    renames = _written(tmp_path, _RENAMES)
    maps = _written(tmp_path, _MAP_BYPASSES)
    probes = _written(tmp_path, _PROBE_BYPASSES)
    _written(tmp_path, _ROUTED)

    assert _modules_where(tmp_path, _mentions(SET_ASIDE_VERDICTS)) == verdicts
    assert _held_reading_builders(tmp_path) == readings
    assert set(_modules_where(tmp_path, _imports_under_another_name)) >= set(renames)
    assert _modules_where(tmp_path, _maps_to_a_health_class) == maps
    assert set(_modules_where(tmp_path, _mentions(PROBES))) == {*probes, "probe_imported_as.py"}


RULED_OUT_PARTS = frozenset({"is_fresh", "valid_until"}), frozenset({"is_exhausted"})


def _restates_ruled_out(root: Path, pattern: str) -> list[str]:
    """``module:function`` for each function reading both a row's freshness and its exhaustion."""
    restated = []
    for path in sorted(root.glob(pattern)):
        for function in walk_nodes(parsed_file(path)):
            if not isinstance(function, ast.FunctionDef):
                continue
            read = {_named(node) for node in ast.walk(function)} | {
                "valid_until"
                for node in ast.walk(function)
                if isinstance(node, ast.keyword) and (node.arg or "").startswith("valid_until")
            }
            if all(read & part for part in RULED_OUT_PARTS):
                restated.append(f"{path.relative_to(root)}:{function.name}")
    return restated


def test_only_the_health_row_decides_an_account_is_ruled_out(tmp_path: Path) -> None:
    (tmp_path / "copied.py").write_text(
        "def usable(rows, now):\n    return [row for row in rows if not (row.is_fresh(now) and row.is_exhausted)]\n",
        encoding="utf-8",
    )
    (tmp_path / "queried.py").write_text(
        "def none_usable(rows, now):\n    return all(row.is_exhausted for row in rows.filter(valid_until__gt=now))\n",
        encoding="utf-8",
    )
    (tmp_path / "routed.py").write_text(
        "def usable(rows, now):\n    return [row for row in rows if not row.is_ruled_out(now)]\n", encoding="utf-8"
    )

    assert _restates_ruled_out(SRC, "teatree/credential_*.py") == []
    assert _restates_ruled_out(tmp_path, "*.py") == ["copied.py:usable", "queried.py:none_usable"]

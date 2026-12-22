"""A moved head of a colleague merge request is decided in one place, on one record of the head the review took."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules, src_modules

JUDGE = "loop/scanners/reviewed_pr_head.py"
RECORD_HOME = "core/modelkit/review_state.py"
RECORD_WRITER = "core/models/ticket_evidence.py"
READERS_OF_THE_RECORD = (JUDGE, "loop/scanners/reviewer_prs.py", "core/review/pr_open_state.py")
NEW_HEAD_KIND = "reviewer_pr.new_sha"
REVIEWED_HEAD_KEY = "reviewed_sha"
READER = "reviewed_head"
KEYS_THE_JUDGE_NEVER_READS = {"discharged_sha", "last_review_state", "review_run_head_by_task"}
_EXTRA_WRITES = {"set_keys", "pop_keys", "merge_into_dicts"}
_ROW_WRITES = {"create", "update", "update_or_create", "get_or_create", "bulk_create"}
_ROW_DEFAULTS = {"defaults", "create_defaults"}
_DICT_WRITES = {"pop", "setdefault"}

type Modules = dict[str, ast.Module]


def _named(modules: tuple[tuple[Path, ast.Module], ...], root: Path) -> Modules:
    return {str(path.relative_to(root)): tree for path, tree in modules}


def _aliases(modules: Modules, value: str) -> frozenset[str]:
    """Every module-level name bound to *value*, so a constant spelling of it is the same marker."""
    names: set[str] = set()
    for tree in modules.values():
        for node in tree.body:
            if isinstance(node, ast.Assign) and _is_literal(node.value, value):
                names |= {target.id for target in node.targets if isinstance(target, ast.Name)}
            elif (
                isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and _is_literal(node.value, value)
            ):
                names.add(node.target.id)
    return frozenset(names)


def _is_literal(node: ast.AST | None, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


class _Marker:
    """One marker's spellings in one module: the literal, a constant bound to it, and names bound to a container."""

    def __init__(self, tree: ast.Module, value: str, aliases: frozenset[str]) -> None:
        self.value = value
        self.aliases = aliases
        self.bindings: dict[str, list[ast.expr]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.bindings.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                self.bindings.setdefault(node.target.id, []).append(node.value)

    def spelled(self, node: ast.AST | None) -> bool:
        return (
            _is_literal(node, self.value)
            or (isinstance(node, ast.Name) and node.id in self.aliases)
            or (isinstance(node, ast.Attribute) and node.attr in self.aliases)
        )

    def held(self, node: ast.AST | None, depth: int = 0) -> bool:
        """Whether *node* is a container that names the marker: a dict key, an element, ``dict(key=…)`` or a name."""
        if node is None or depth > 3:
            return False
        if isinstance(node, ast.Dict):
            return any(self.spelled(key) for key in node.keys)
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            return any(self.spelled(element) or self.held(element, depth + 1) for element in node.elts)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            return any(keyword.arg == self.value for keyword in node.keywords) or any(
                self.held(arg, depth + 1) for arg in node.args
            )
        if isinstance(node, ast.Name):
            return any(self.held(bound, depth + 1) for bound in self.bindings.get(node.id, ()))
        return False

    def written(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store | ast.Del):
            return self.spelled(node.slice)
        if not isinstance(node, ast.Call):
            return False
        method = node.func.attr if isinstance(node.func, ast.Attribute) else ""
        if method in _DICT_WRITES and node.args and self.spelled(node.args[0]):
            return True
        if method == "update" and node.args and self.held(node.args[0]):
            return True
        return any(self._writes_through(method, keyword) for keyword in node.keywords)

    def _writes_through(self, method: str, keyword: ast.keyword) -> bool:
        if keyword.arg in _EXTRA_WRITES:
            return self.held(keyword.value)
        if method not in _ROW_WRITES:
            return False
        if keyword.arg == "extra":
            return self.held(keyword.value)
        return (
            keyword.arg in _ROW_DEFAULTS
            and isinstance(keyword.value, ast.Dict)
            and any(
                _is_literal(key, "extra") and self.held(value)
                for key, value in zip(keyword.value.keys, keyword.value.values, strict=True)
            )
        )


def _signal_kind(node: ast.AST) -> ast.expr | None:
    if not isinstance(node, ast.Call):
        return None
    if (kind := next((keyword.value for keyword in node.keywords if keyword.arg == "kind"), None)) is not None:
        return kind
    callee = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
    return node.args[0] if callee == "ScanSignal" and node.args else None


def _building_a_new_head_signal(modules: Modules) -> set[str]:
    aliases = _aliases(modules, NEW_HEAD_KIND)
    found: set[str] = set()
    for module, tree in modules.items():
        marker = _Marker(tree, NEW_HEAD_KIND, aliases)
        if any(marker.spelled(_signal_kind(node)) for node in ast.walk(tree)):
            found.add(module)
    return found


def _writing_the_reviewed_head(modules: Modules) -> set[str]:
    aliases = _aliases(modules, REVIEWED_HEAD_KEY)
    found: set[str] = set()
    for module, tree in modules.items():
        marker = _Marker(tree, REVIEWED_HEAD_KEY, aliases)
        if any(marker.written(node) for node in ast.walk(tree)):
            found.add(module)
    return found


def _reads_the_record_off_extra(node: ast.AST, marker: "_Marker") -> bool:
    """``extra.get("reviewed_sha")``, ``extra["reviewed_sha"]`` or ``KeyTextTransform("reviewed_sha", …)``."""
    if isinstance(node, ast.keyword) and node.arg:
        return f"__extra__{REVIEWED_HEAD_KEY}__" in f"__{node.arg}__"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        return marker.spelled(node.args[0]) and "extra" in ast.unparse(node.func.value)
    if isinstance(node, ast.Subscript):
        return marker.spelled(node.slice) and "extra" in ast.unparse(node.value)
    callee = node.func.id if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) else ""
    return callee == "KeyTextTransform" and bool(node.args) and marker.spelled(node.args[0])


def _reading_the_record_off_extra(modules: Modules) -> set[str]:
    aliases = _aliases(modules, REVIEWED_HEAD_KEY)
    found: set[str] = set()
    for module, tree in modules.items():
        marker = _Marker(tree, REVIEWED_HEAD_KEY, aliases)
        if any(_reads_the_record_off_extra(node, marker) for node in ast.walk(tree)):
            found.add(module)
    return found


def _defining_the_reader(modules: Modules) -> set[str]:
    return {
        module
        for module, tree in modules.items()
        if any(isinstance(node, ast.FunctionDef) and node.name.lstrip("_") == READER for node in ast.walk(tree))
    }


def _spelling(tree: ast.Module) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def _naming(tree: ast.Module) -> set[str]:
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


def test_only_the_judge_builds_the_new_head_signal() -> None:
    assert _building_a_new_head_signal(_named(src_modules(), SRC_DIR)) == {JUDGE}


def test_only_the_mint_its_re_aim_and_the_rebind_write_the_reviewed_head() -> None:
    assert _writing_the_reviewed_head(_named(src_modules(), SRC_DIR)) == {RECORD_WRITER}


def test_the_judge_the_listing_and_the_admission_read_the_reviewed_head_through_its_one_home() -> None:
    modules = _named(src_modules(), SRC_DIR)

    assert _defining_the_reader(modules) == {RECORD_HOME}
    home = modules[RECORD_HOME]
    marker = _Marker(home, REVIEWED_HEAD_KEY, _aliases(modules, REVIEWED_HEAD_KEY))
    for fn in home.body:
        if isinstance(fn, ast.FunctionDef) and fn.name != READER:
            assert not any(_reads_the_record_off_extra(node, marker) for node in ast.walk(fn)), fn.name
    for module in READERS_OF_THE_RECORD:
        assert READER in _naming(modules[module]), module
        assert REVIEWED_HEAD_KEY not in _spelling(modules[module]), module
    assert not _spelling(modules[JUDGE]) & KEYS_THE_JUDGE_NEVER_READS


def test_every_other_module_reads_the_reviewed_head_through_its_one_home() -> None:
    assert _reading_the_record_off_extra(_named(src_modules(), SRC_DIR)) == {RECORD_HOME}


def test_the_scan_sees_every_direct_read_of_the_reviewed_head(tmp_path: Path) -> None:
    planted = {
        "by_get.py": "head = (ticket.extra or {}).get('reviewed_sha', '')\n",
        "by_subscript.py": "head = extra['reviewed_sha']\n",
        "by_sql.py": "armed = KeyTextTransform('reviewed_sha', 'ticket__extra')\n",
        "by_path.py": "rows.filter(ticket__extra__reviewed_sha=head)\n",
        "by_constant.py": "KEY = 'reviewed_sha'\nhead = self._extra().get(KEY)\n",
        "a_stamp.py": "head = stamp.get('reviewed_sha')\n",
        "a_verdict.py": "head = verdict.reviewed_sha\n",
    }
    for name, text in planted.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    assert _reading_the_record_off_extra(_named(parsed_modules(tmp_path), tmp_path)) == {
        "by_get.py",
        "by_subscript.py",
        "by_sql.py",
        "by_constant.py",
        "by_path.py",
    }


def test_the_scan_sees_every_spelling_of_a_second_home(tmp_path: Path) -> None:
    planted = {
        "signal_by_keyword.py": "ScanSignal(kind='reviewer_pr.new_sha', summary='', payload={})\n",
        "signal_by_position.py": "ScanSignal('reviewer_pr.new_sha', '', {})\n",
        "signal_by_constant.py": "KIND = 'reviewer_pr.new_sha'\nScanSignal(kind=KIND, summary='', payload={})\n",
        "set_keys.py": "ticket.merge_extra(set_keys={'reviewed_sha': head})\n",
        "eraser.py": "ticket.merge_extra(pop_keys=['reviewed_sha'])\n",
        "constant_key.py": "KEY = 'reviewed_sha'\nticket.merge_extra(set_keys={KEY: head})\n",
        "dict_call.py": "ticket.merge_extra(set_keys=dict(reviewed_sha=head))\n",
        "variable.py": "keys = {'reviewed_sha': head}\nticket.merge_extra(set_keys=keys)\n",
        "row_update.py": "Ticket.objects.filter(pk=1).update(extra={'reviewed_sha': head})\n",
        "row_create.py": "Ticket.objects.create(extra={'reviewed_sha': head})\n",
        "row_defaults.py": "Ticket.objects.get_or_create(defaults={'extra': {'reviewed_sha': head}})\n",
        "subscript.py": "extra['reviewed_sha'] = head\n",
        "deletion.py": "del extra['reviewed_sha']\n",
        "dict_pop.py": "extra.pop('reviewed_sha', None)\n",
        "second_reader.py": "def _reviewed_head(ticket):\n    return ticket.extra['reviewed_sha']\n",
    }
    for name, source in planted.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    modules = _named(parsed_modules(tmp_path), tmp_path)

    assert _building_a_new_head_signal(modules) == {name for name in planted if name.startswith("signal_")}
    assert _writing_the_reviewed_head(modules) == {
        name for name in planted if not name.startswith(("signal_", "second_reader"))
    }
    assert _defining_the_reader(modules) == {"second_reader.py"}


def test_a_review_verdict_column_of_the_same_name_is_no_second_home(tmp_path: Path) -> None:
    (tmp_path / "verdict.py").write_text(
        "ReviewVerdict.objects.update_or_create(reviewed_sha=head, defaults={'verdict': 'hold'})\n"
        "MergeClear.objects.filter(reviewed_sha=head).update(reviewed_sha=other)\n"
        "envelope = {'reviewed_sha': head}\n",
        encoding="utf-8",
    )

    assert _writing_the_reviewed_head(_named(parsed_modules(tmp_path), tmp_path)) == set()

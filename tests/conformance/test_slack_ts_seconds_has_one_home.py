"""A Slack ``ts`` read as epoch seconds, zero when it is not one, has one home: ``teatree.types.ts_seconds``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/types.py"
SLACK_TIME_KEYS = frozenset({"ts", "thread_ts", "event_ts", "latest_reply"})


def _is_call_of(node: ast.AST | None, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name


def _float_argument(node: ast.AST | None) -> ast.AST | None:
    if not isinstance(node, ast.Call) or not _is_call_of(node, "float") or len(node.args) != 1:
        return None
    argument = node.args[0]
    if isinstance(argument, ast.Call) and _is_call_of(argument, "str") and len(argument.args) == 1:
        return argument.args[0]
    return argument


def _converted_names(statement: ast.stmt) -> set[str]:
    if not isinstance(statement, ast.Return | ast.Assign | ast.AnnAssign):
        return set()
    value = statement.value
    expressions = (value.body, value.orelse) if isinstance(value, ast.IfExp) else (value,)
    return {arg.id for expression in expressions if isinstance(arg := _float_argument(expression), ast.Name)}


def _value_error_fallbacks(node: ast.Try) -> set[str]:
    return {
        ast.unparse(statement.value)
        for handler in node.handlers
        if handler.type is not None and "ValueError" in ast.unparse(handler.type)
        for statement in handler.body
        if isinstance(statement, ast.Return | ast.Assign | ast.AnnAssign) and statement.value is not None
        if isinstance(statement, ast.Return) or ast.unparse(statement.value) == "math.nan"
    }


def _lenient_parser(node: ast.AST) -> bool:
    if not isinstance(node, ast.Try):
        return False
    names = {name for statement in node.body for name in _converted_names(statement)}
    defaults = _value_error_fallbacks(node)
    return bool(names and defaults & {"0.0", "0", "math.nan"}) or (
        "None" in defaults and bool(names & (SLACK_TIME_KEYS | {"slack_ts", "stamp"}))
    )


def _reads_a_slack_time(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "slack_ts"
    if isinstance(node, ast.Attribute):
        return node.attr in SLACK_TIME_KEYS | {"slack_ts"}
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in SLACK_TIME_KEYS
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return any(map(_reads_a_slack_time, node.values))
    if isinstance(node, ast.Call) and ast.unparse(node.func) == "ScanCursor.objects.last_read":
        return True
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and bool(node.args)
        and isinstance(key := node.args[0], ast.Constant)
        and key.value in SLACK_TIME_KEYS
    )


def _slack_float_conversion(node: ast.AST) -> bool:
    inner = _float_argument(node)
    return inner is not None and _reads_a_slack_time(inner)


def _slack_datetime_conversion(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "fromtimestamp":
        return False
    for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
        inner = _float_argument(argument)
        if inner is not None and (
            _reads_a_slack_time(inner) or (isinstance(inner, ast.Name) and inner.id in SLACK_TIME_KEYS | {"slack_ts"})
        ):
            return True
    return False


def _other_parsers(root: Path) -> list[str]:
    locations = {
        (path.relative_to(root), node.lineno)
        for path in python_files(root)
        if path.relative_to(root).as_posix() != HOME
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _lenient_parser(node) or _slack_float_conversion(node) or _slack_datetime_conversion(node)
    }
    return [f"{path}:{line}" for path, line in sorted(locations)]


def test_no_module_reads_a_slack_time_on_its_own() -> None:
    assert _other_parsers(SRC) == []


def test_the_scan_sees_every_shape_of_a_second_parser(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def a(ts):\n"
        "    try:\n"
        "        return float(ts)\n"
        "    except ValueError:\n"
        "        return 0.0\n"
        "def b(ts):\n"
        "    try:\n"
        "        return float(ts) if isinstance(ts, str) else 0.0\n"
        "    except (TypeError, ValueError):\n"
        "        return 0.0\n"
        "c = float(str(reply.get('ts') or 0))\n"
        "def d(stamp):\n"
        "    try:\n"
        "        return float(stamp)\n"
        "    except ValueError:\n"
        "        return None\n"
        "e = float(ts)\n"
        "cursor = float(ScanCursor.objects.last_read(scope) or 0)\n"
        "f = float(state.get('peril_at') or 0)\n"
        "def g(cell):\n"
        "    try:\n"
        "        return float(cell.strip())\n"
        "    except ValueError:\n"
        "        return 0.0\n"
        "def h(ts):\n"
        "    try:\n"
        "        seconds = float(ts) if isinstance(ts, str | int | float) else 0.0\n"
        "    except (ValueError, OverflowError):\n"
        "        return 0.0\n"
        "    return seconds if math.isfinite(seconds) else 0.0\n",
        encoding="utf-8",
    )

    assert _other_parsers(tmp_path) == [
        "second.py:2",
        "second.py:7",
        "second.py:11",
        "second.py:13",
        "second.py:18",
        "second.py:26",
    ]


def test_the_scan_sees_timestamp_parses_nested_inside_datetime_calls(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "root = dt.datetime.fromtimestamp(float(str(ts)), tz=dt.UTC)\n"
        "cadence = dt.datetime.fromtimestamp(float(slack_ts), tz=dt.UTC)\n"
        "shown = dt.datetime.fromtimestamp(float(message.get('ts')), tz=dt.UTC).replace(microsecond=0)\n",
        encoding="utf-8",
    )
    assert _other_parsers(tmp_path) == ["second.py:1", "second.py:2", "second.py:3"]


def test_the_scan_sees_timestamp_parses_of_message_fields(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "shown = dt.datetime.fromtimestamp(float(message['ts']), tz=dt.UTC)\n"
        "elapsed = now - float(unit.slack_ts)\n"
        "age = now - float(str(signal['ts']))\n",
        encoding="utf-8",
    )
    assert _other_parsers(tmp_path) == ["second.py:1", "second.py:2", "second.py:3"]


def test_the_scan_detects_a_copy_of_the_shared_parser(tmp_path: Path) -> None:
    tree = ast.parse((SRC / HOME).read_text(encoding="utf-8"))
    parser = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "ts_seconds")
    (tmp_path / "second.py").write_text(ast.unparse(parser), encoding="utf-8")
    assert _other_parsers(tmp_path)

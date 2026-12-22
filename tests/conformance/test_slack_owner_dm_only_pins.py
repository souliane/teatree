"""The owner-DM-only Slack rules have one home each and run before the transport; every text send passes the contract.

A planted module next to each scan shows the scan sees a second definition or a send that skips its check.
"""

import ast
import re
from pathlib import Path

from teatree.backends.slack.credential_check import CONTENT_METHODS
from teatree.backends.slack.routing import DM_OPEN_METHOD, DM_WRITE_METHODS, READ_METHODS
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

SLACK = SRC_DIR / "backends" / "slack"
BOT = SLACK / "bot.py"
#: Reached by a full bot only: a dm_only bot refuses it before any call.
REFUSED_UNDER_THE_PIN = frozenset({"conversations.join"})
_METHOD = re.compile(r"^[a-z]+\.[a-zA-Z.]+$")
RULES = frozenset({"assert_owner_call", "assert_no_channel_reach", "assert_read"})


def _name(node: ast.expr) -> str:
    return getattr(node, "attr", getattr(node, "id", ""))


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def _method_of(call: ast.Call) -> str:
    first = call.args[0] if call.args else None
    return first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""


def _unlisted_methods(root: Path) -> list[str]:
    listed = READ_METHODS | DM_WRITE_METHODS | {DM_OPEN_METHOD} | REFUSED_UNDER_THE_PIN
    return sorted(
        f"{path.name}: {method}"
        for path in root.glob("*.py")
        for call in _calls(parsed_file(path))
        if _METHOD.match(method := _method_of(call)) and method not in listed
    )


def test_every_slack_method_the_backend_calls_is_named_by_the_owner_dm_lists(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text('post("pins.add", {})\nget("users.info", {})\n', encoding="utf-8")

    assert _unlisted_methods(SLACK) == []
    assert _unlisted_methods(tmp_path) == ["planted.py: pins.add"]


def _functions(tree: ast.AST) -> list[ast.FunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)]


def _transport_calls(function: ast.FunctionDef) -> list[ast.Call]:
    return [
        call
        for call in _calls(function)
        if isinstance(call.func, ast.Attribute)
        and call.func.attr in {"post", "get"}
        and _name(getattr(call.func, "value", ast.Name(id=""))) == "_http"
    ]


def _unguarded_transport(path: Path) -> list[str]:
    broken = []
    for function in _functions(parsed_file(path)):
        if not (transport := _transport_calls(function)):
            continue
        guards = [call.lineno for call in _calls(function) if _name(call.func) in RULES]
        if not guards or min(guards) > min(call.lineno for call in transport):
            broken.append(function.name)
    return broken


def test_the_bot_reaches_its_transport_only_after_the_owner_dm_rule(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "class Bot:\n    def leak(self):\n        return self._http.post('chat.postMessage', token='', json={})\n",
        encoding="utf-8",
    )

    assert _unguarded_transport(BOT) == []
    assert sorted(f.name for f in _functions(parsed_file(BOT)) if _transport_calls(f)) == ["_post", "get"]
    assert _unguarded_transport(tmp_path / "planted.py") == ["leak"]


def _rule_callers(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if any(_name(call.func) in RULES for call in _calls(parsed_file(path)))
    )


def test_the_owner_dm_rules_are_asked_only_by_the_bot() -> None:
    assert _rule_callers(SRC_DIR) == ["backends/slack/bot.py"]


def _sends_skipping_the_contract(root: Path) -> list[str]:
    broken = []
    for path in sorted(root.glob("*.py")):
        for function in _functions(parsed_file(path)):
            sends = [call.lineno for call in _calls(function) if _method_of(call) in CONTENT_METHODS]
            checks = [
                call.lineno
                for call in _calls(function)
                if _name(call.func) == "check"
                and _name(getattr(call.func, "value", ast.Name(id=""))) == "admin_post_contract"
            ]
            if sends and (not checks or min(checks) > min(sends)):
                broken.append(f"{path.name}:{function.name}")
    return broken


def test_every_text_send_of_the_slack_backend_passes_the_admin_post_contract_first(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "def shout(poster, message):\n    return poster('chat.postMessage', message.payload())\n", encoding="utf-8"
    )

    assert _sends_skipping_the_contract(SLACK) == []
    assert _sends_skipping_the_contract(tmp_path) == ["planted.py:shout"]


def test_every_slack_bot_is_built_saying_whether_it_is_pinned_and_the_loader_alone_resolves_the_profile() -> None:
    built = [
        (path.relative_to(SRC_DIR).as_posix(), call)
        for path in python_files(SRC_DIR)
        for call in _calls(parsed_file(path))
        if _name(call.func) == "SlackBotBackend"
    ]
    resolvers = {
        path.relative_to(SRC_DIR).as_posix()
        for path in python_files(SRC_DIR)
        if path.name != "backend_registry.py"
        and any(_name(call.func) == "resolve_slack_owner_dm_only" for call in _calls(parsed_file(path)))
    }

    assert [module for module, call in built if "pinned_to_owner" not in {k.arg for k in call.keywords}] == []
    assert "backends/loader.py" in {module for module, _ in built}
    assert resolvers == {"backends/loader.py"}

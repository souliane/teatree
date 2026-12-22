"""The wording screen lives in route_send: every send passes through it, and only the declared row reads a target."""

import ast
from pathlib import Path

from tests.conformance._src_tree import package_modules, parse_file

PROXY = "core/send_proxy.py"
DRAIN = "core/notify_question_drains.py"
NOTIFY = "core/notify.py"
BLOCKS = "core/publishing/slack_blocks.py"
#: The last check before Slack: an owner DM skips the wording screen, so its credential check reads every sent string.
EGRESS_CHECK = "backends/slack/credential_check.py"
READER_HOME = "config/repos_row.py"
SCREEN = "core/review/outbound_wording.py"
SENDS = {
    PROXY: "route_forge_write",
    "core/on_behalf_egress.py": "_route_colleague_send",
    "core/reply_transport.py": "_route_reply",
    "core/notify.py": "_route_through_send_proxy",
}
SCREENING = frozenset(
    {
        "outbound_text_refusal",
        "chat_text_refusal",
        "wording_refusal",
        "wording_reason",
        "machinery_refusal",
        "held_wording",
        "hold_for_the_owner",
        "wording_waived",
    }
)
#: The nit lane checks a finding before it composes the note, to have it rephrased; the note is screened again.
NIT_PRECHECK = "core/review/nit_lane.py"
SCREEN_PATH = {
    PROXY: ("route_send", "held_wording", "route_forge_write"),
    "core/on_behalf_egress.py": ("_route_colleague_send", "routed_channel_text"),
    "core/reply_transport.py": ("_route_reply",),
    READER_HOME: ("readers_of",),
}
_SPLITTERS = frozenset({"split", "rsplit", "partition", "rpartition"})


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def _called(node: ast.AST) -> set[str]:
    return {
        call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute | ast.Name)
    }


def _methods_called(node: ast.AST) -> set[str]:
    return {
        call.func.attr for call in ast.walk(node) if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    }


def _is_colon(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == ":"


def _reads_an_address(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and "://" in node.value
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _SPLITTERS:
        return bool(node.args) and _is_colon(node.args[0])
    return isinstance(node, ast.Compare) and _is_colon(node.left)


def _address_reads(tree: ast.AST) -> list[int]:
    return sorted(node.lineno for node in ast.walk(tree) if _reads_an_address(node))


def test_every_send_goes_through_route_send_and_none_screens_its_own_text() -> None:
    modules = package_modules()
    sends = {path: _called(_functions(modules[path])[name]) for path, name in SENDS.items()}

    assert {path: ("route_send" in called, sorted(called & SCREENING)) for path, called in sends.items()} == {
        path: (True, []) for path in SENDS
    }


def test_the_screen_is_asked_by_route_send_alone_beside_the_review_prechecks() -> None:
    modules = package_modules()
    holders = sorted(path for path, tree in modules.items() if "held_wording" in _methods_called(tree))
    screeners = sorted(
        path
        for path, tree in modules.items()
        if path != SCREEN and _called(tree) & {"outbound_text_refusal", "chat_text_refusal"}
    )

    assert (holders, screeners) == ([PROXY], sorted({PROXY, NIT_PRECHECK}))


def test_a_withheld_card_is_predicted_by_the_screen_route_send_asks_and_by_no_second_one() -> None:
    modules = package_modules()
    askers = sorted(path for path, tree in modules.items() if "wording_reason" in _methods_called(tree))
    predicted = _called(_functions(modules[DRAIN])["send_refusals"])
    sent = _called(_functions(modules[NOTIFY])["_operator_proxy_refusal"])

    assert (askers, {"notice", "wording_reason"} <= predicted, "notice" in sent) == (sorted({PROXY, DRAIN}), True, True)


def _names_passed(function: ast.AST, callee: str) -> set[str]:
    calls = [
        call
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == callee
    ]
    names = {
        node.id for call in calls for argument in call.args for node in ast.walk(argument) if isinstance(node, ast.Name)
    }
    return names | {keyword.arg or "" for call in calls for keyword in call.keywords}


def test_a_posts_wording_reads_what_it_shows_and_its_other_checks_read_every_string_it_sends() -> None:
    modules = package_modules()
    proxy = _functions(modules[PROXY])
    walkers = sorted(
        path for path, tree in modules.items() if path != BLOCKS and "transmitted_strings" in _called(tree)
    )
    redacted = {node.attr for node in ast.walk(proxy["_safe_redact"]) if isinstance(node, ast.Attribute)}

    assert (
        walkers,
        {"scanned_text", "transmitted_strings"} <= _called(proxy["with_blocks"]),
        "sent" in _names_passed(proxy["wording_reason"], "chat_text_refusal"),
        "transmitted" in redacted,
        "sent" in _names_passed(_functions(modules[SCREEN])["wording_refusal"], "carries_secret"),
    ) == ([EGRESS_CHECK, PROXY], True, True, True, True)


def test_only_the_declared_row_reads_a_target_and_only_the_wording_screen_asks_it() -> None:
    modules = package_modules()

    readers = sorted(path for path, tree in modules.items() if "named_by" in _methods_called(tree))
    askers = sorted(path for path, tree in modules.items() if "readers_of" in _methods_called(tree))

    assert (readers, askers) == ([READER_HOME], [SCREEN])


def test_no_function_on_the_screen_path_tells_an_address_apart_itself() -> None:
    modules = package_modules()
    found = {
        f"{path}:{name}": lines
        for path, names in SCREEN_PATH.items()
        for name in names
        if (lines := _address_reads(_functions(modules[path])[name]))
    }
    found |= {SCREEN: lines} if (lines := _address_reads(modules[SCREEN])) else {}

    assert found == {}


def test_the_scan_sees_a_send_that_tells_an_address_apart(tmp_path: Path) -> None:
    (tmp_path / "send.py").write_text(
        "def send(target):\n"
        '    if "://" in target:\n'
        '        host, _, path = target.partition(":")\n'
        '    if ":" in target:\n'
        "        hold(target)\n",
        encoding="utf-8",
    )

    assert _address_reads(parse_file(tmp_path / "send.py")) == [2, 3, 4]

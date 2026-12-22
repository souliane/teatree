"""Fitness function: an outbound Slack body goes out as written, never hard-wrapped by width.

Slack wraps a paragraph to the reader's window by itself, so a break inserted at a
fixed width lands in the middle of a sentence. Two halves keep that true:

- every text-bearing Slack wire call (``chat.postMessage``, ``chat.update``,
  ``files.completeUploadExternal``) is named only by ``backends/slack/egress.py``, and
  every raw ``httpx`` call in the Slack backend is accounted for, so the egress stays
  one seam a reader can check;
- no module in ``src/teatree`` wraps by width: no ``textwrap`` import, no width wrapper
  or width constant, and no ``wrap_exempt_reason`` escape (nothing is left to escape).

Each half carries an anti-vacuity control: a green here is only meaningful if the
checker is shown to flag the violation it looks for.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"

_TEXT_BEARING_METHODS = frozenset({"chat.postMessage", "chat.update", "files.completeUploadExternal"})

#: The only module that may NAME a text-bearing method in a call; ``bot`` dispatches on a *method* parameter.
_EGRESS_MODULES = frozenset({"backends/slack/egress.py"})

#: Slack-backend modules that call ``httpx`` directly rather than through ``SlackHttpClient``.
_RAW_HTTP_MODULES = {
    "backends/slack/http.py": "the shared transport",
    "backends/slack/reactions.py": "reactions.add / reactions.get carry no text",
    "backends/slack/socket_mode.py": "apps.connections.open carries no text",
}

#: Names a width wrapper would bring back.
_WRAPPER_NAMES = frozenset({"wrap_slack_message", "slack_line_violations", "WRAP_WIDTH", "wrap_exempt_reason"})


def _rel(path: Path) -> str:
    return path.relative_to(_SRC).as_posix()


def _source_files() -> list[Path]:
    return sorted(p for p in _SRC.rglob("*.py") if "__pycache__" not in p.parts)


def _posts_message_text(source: str) -> bool:
    """Whether *source* passes a text-bearing Slack method as a call ARGUMENT (a docstring mention is not one)."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            args = [*node.args, *(kw.value for kw in node.keywords)]
            if any(isinstance(a, ast.Constant) and a.value in _TEXT_BEARING_METHODS for a in args):
                return True
    return False


def _calls_httpx_directly(source: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "httpx"
        for node in ast.walk(ast.parse(source))
    )


def _width_wrapping(source: str) -> list[str]:
    """Every ``textwrap`` import and every wrapper name defined, assigned, passed or taken as a parameter."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(alias.name == "textwrap" for alias in node.names):
            found.append("import textwrap")
        elif isinstance(node, ast.ImportFrom) and node.module == "textwrap":
            found.append("from textwrap import")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in _WRAPPER_NAMES:
            found.append(f"def {node.name}")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in _WRAPPER_NAMES:
            found.append(node.id)
        elif isinstance(node, ast.keyword) and node.arg in _WRAPPER_NAMES:
            found.append(f"{node.arg}=")
        elif isinstance(node, ast.arg) and node.arg in _WRAPPER_NAMES:
            found.append(f"parameter {node.arg}")
    return found


class TestOneEgressSeam:
    def test_every_text_bearing_method_is_named_only_by_the_egress(self) -> None:
        assert {_rel(p) for p in _source_files() if _posts_message_text(p.read_text())} == _EGRESS_MODULES

    def test_every_raw_httpx_call_site_in_the_slack_backend_is_accounted_for(self) -> None:
        backend = _SRC / "backends" / "slack"
        raw = {_rel(p) for p in backend.rglob("*.py") if "__pycache__" not in p.parts}
        assert {path for path in raw if _calls_httpx_directly((_SRC / path).read_text())} == set(_RAW_HTTP_MODULES)


class TestNothingWrapsByWidth:
    def test_no_module_wraps_an_outbound_body_by_width(self) -> None:
        offenders = {_rel(p): found for p in _source_files() if (found := _width_wrapping(p.read_text()))}

        assert offenders == {}


class TestCheckerIsAntiVacuous:
    def test_a_planted_bypassing_call_site_is_flagged(self) -> None:
        assert _posts_message_text('poster("chat.postMessage", token=t, json=body, idempotent=False)')

    def test_a_planted_keyword_bypass_is_flagged(self) -> None:
        assert _posts_message_text('self._post(method="chat.postMessage", payload=p)')

    def test_a_docstring_mention_is_not_flagged(self) -> None:
        assert not _posts_message_text('"""Every chat.postMessage body."""\nx = 1')

    def test_a_planted_raw_httpx_egress_is_flagged(self) -> None:
        assert _calls_httpx_directly('httpx.post(url, json={"text": body})')

    def test_a_planted_textwrap_fill_on_a_slack_body_is_flagged(self) -> None:
        planted = "import textwrap\nbackend.post_reply(channel=c, ts=t, text=textwrap.fill(body, 90))\n"

        assert _width_wrapping(planted) == ["import textwrap"]

    def test_a_planted_wrapper_and_its_escape_are_flagged(self) -> None:
        planted = "WRAP_WIDTH = 90\ndef wrap_slack_message(text): ...\npost(text=t, wrap_exempt_reason='x')\n"

        assert sorted(_width_wrapping(planted)) == ["WRAP_WIDTH", "def wrap_slack_message", "wrap_exempt_reason="]

    def test_plain_prose_is_not_flagged(self) -> None:
        assert _width_wrapping("backend.post_reply(channel=c, ts=t, text=body)\n") == []


def _posts_before_the_admin_contract(source: str) -> list[str]:
    """Each function that sends a text-bearing Slack call without first running ``admin_post_contract.check``."""
    unchecked: list[str] = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        checked_at = next(
            (index for index, statement in enumerate(function.body) if _runs_the_admin_contract(statement)), None
        )
        for index, statement in enumerate(function.body):
            if _posts_message_text(ast.unparse(statement)) and (checked_at is None or checked_at > index):
                unchecked.append(function.name)
    return unchecked


def _runs_the_admin_contract(statement: ast.stmt) -> bool:
    call = statement.value if isinstance(statement, ast.Expr) else None
    return (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "check"
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "admin_post_contract"
    )


class TestEveryAdminBoundMessagePassesTheOneContract:
    def test_every_text_bearing_send_in_the_egress_runs_the_contract_first(self) -> None:
        assert _posts_before_the_admin_contract((_SRC / "backends" / "slack" / "egress.py").read_text()) == []

    def test_a_planted_send_without_the_contract_is_flagged(self) -> None:
        planted = 'def leak(poster, message):\n    return poster("chat.postMessage", message.payload())\n'

        assert _posts_before_the_admin_contract(planted) == ["leak"]

    def test_a_planted_branch_that_posts_before_the_contract_is_flagged(self) -> None:
        planted = (
            "def leak(poster, message, quick):\n"
            '    if quick:\n        return poster("chat.update", message.payload())\n'
            "    admin_post_contract.check(message.for_admins())\n"
            '    return poster("chat.postMessage", message.payload())\n'
        )

        assert _posts_before_the_admin_contract(planted) == ["leak"]

    def test_a_send_after_the_contract_passes(self) -> None:
        guarded = (
            "def send(poster, message):\n"
            "    admin_post_contract.check(message.for_admins())\n"
            '    return poster("chat.postMessage", message.payload())\n'
        )

        assert _posts_before_the_admin_contract(guarded) == []

"""Agents talk to agents through the mailbox; Slack is for people, so no peer-message path reaches a Slack sender."""

import ast
from collections.abc import Mapping

from tests.conformance._src_tree import REPO_ROOT, src_modules

PEER_PATHS = frozenset(
    {
        "src/teatree/agents/live_mailbox.py",
        "src/teatree/agents/live_mailbox_client.py",
        "src/teatree/agents/live_delivery.py",
        "src/teatree/agents/live_federation.py",
        "src/teatree/agents/lane_b/mailbox.py",
        "src/teatree/mcp/agent_mailbox.py",
        "src/teatree/agents/coordinator_peer_messenger.py",
        "src/teatree/agents/coordinator_escalation.py",
        "src/teatree/core/answering/escalation.py",
    }
)
COORDINATOR_ACTIONS = "src/teatree/core/answering/coordinator_actions.py"
PEER_ACTION = "_message_peer"
SLACK_SENDERS = (
    "slack_sdk",
    "teatree.backends.slack",
    "teatree.core.notify",
    "teatree.core.publishing",
    "teatree.core.on_behalf_egress",
    "teatree.core.backend_factory",
)
_SLACK_WORDS = ("slack", "notify", "post", "messaging")


def _imported(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {node.module, *(f"{node.module}.{alias.name}" for alias in node.names)}
    return names


def slack_imports(modules: Mapping[str, ast.Module]) -> list[str]:
    return [
        f"{path}: imports {name}"
        for path in sorted(PEER_PATHS & modules.keys())
        for name in sorted(_imported(modules[path]))
        if name.startswith(SLACK_SENDERS)
    ]


def peer_action_problems(tree: ast.Module) -> list[str]:
    action = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == PEER_ACTION)
    calls = [ast.unparse(node.func) for node in ast.walk(action) if isinstance(node, ast.Call)]
    problems = [f"{PEER_ACTION} calls {call}" for call in calls if any(word in call.lower() for word in _SLACK_WORDS)]
    return problems if "context.messenger" in calls else [*problems, f"{PEER_ACTION} skips the mailbox messenger"]


def _modules() -> dict[str, ast.Module]:
    return {str(path.relative_to(REPO_ROOT)): tree for path, tree in src_modules()}


def test_every_peer_path_is_still_where_the_pin_looks() -> None:
    assert sorted(PEER_PATHS - _modules().keys()) == []


def test_no_peer_path_imports_a_slack_sender() -> None:
    assert slack_imports(_modules()) == []


def test_the_coordinator_message_to_an_agent_goes_through_the_mailbox_messenger_only() -> None:
    assert peer_action_problems(_modules()[COORDINATOR_ACTIONS]) == []


def test_a_peer_path_that_imports_a_slack_sender_is_reported() -> None:
    planted = {"src/teatree/agents/live_mailbox.py": ast.parse("from teatree.core import notify\n")}

    assert slack_imports(planted) == ["src/teatree/agents/live_mailbox.py: imports teatree.core.notify"]


def test_a_peer_action_that_posts_to_slack_is_reported() -> None:
    planted = ast.parse(f"def {PEER_ACTION}(context, arguments):\n    context.backend.post_message('C1', 'hi')\n")

    assert peer_action_problems(planted) == [
        f"{PEER_ACTION} calls context.backend.post_message",
        f"{PEER_ACTION} skips the mailbox messenger",
    ]

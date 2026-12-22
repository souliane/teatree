"""Every audit receipt about a Slack message links that message through the one permalink home."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/utils/slack_links.py"
AUDIT_LINE_MODULES = (
    "teatree/core/on_behalf_egress.py",
    "teatree/core/on_behalf_post_receipt.py",
    "teatree/core/owner_dm/receipt_delivery.py",
    "teatree/core/reply_transport.py",
    "teatree/core/management/commands/review_request_post.py",
    "teatree/forge_writes/receipts.py",
    "teatree/forge_writes/log_text.py",
)
NOT_A_SLACK_MESSAGE = {
    "teatree/core/signals.py",
    "teatree/core/management/commands/_test_plan/mr_post.py",
    "teatree/cli/review/audit.py",
}
POSTED_REF_IS_THE_MESSAGE_LINK = {"teatree/core/reply_transport.py"}


def _tree(name: str) -> ast.Module:
    return ast.parse((SRC / name).read_text(encoding="utf-8"))


def _strings(tree: ast.Module) -> list[str]:
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _published_posts() -> dict[str, list[ast.Call]]:
    found: dict[str, list[ast.Call]] = {}
    for path in python_files(SRC):
        calls = [
            node
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "PublishedPost"
        ]
        if calls:
            found[str(path.relative_to(SRC))] = calls
    return found


def test_no_audit_line_module_hand_builds_a_slack_link() -> None:
    hand_built = {
        name: text
        for name in AUDIT_LINE_MODULES
        for text in _strings(_tree(name))
        if "/archives/" in text or "slack.com" in text
    }

    assert hand_built == {}
    assert any("/archives/" in text for text in _strings(_tree(HOME)))


def test_archive_message_readers_use_the_shared_permalink_parser() -> None:
    readers = (
        "teatree/backends/slack/reactions.py",
        "teatree/core/answering/linked_message.py",
        "teatree/core/slack_read.py",
    )
    for path in readers:
        assert any(
            isinstance(node, ast.Call) and ast.unparse(node.func) == "SlackPermalink.parse"
            for node in ast.walk(_tree(path))
        ), path


def test_every_slack_receipt_names_its_message() -> None:
    unlinked = {
        name
        for name, calls in _published_posts().items()
        if name not in NOT_A_SLACK_MESSAGE | POSTED_REF_IS_THE_MESSAGE_LINK
        and any("message" not in {keyword.arg for keyword in call.keywords} for call in calls)
    }

    assert unlinked == set()
    assert set(_published_posts()) >= {"teatree/core/on_behalf_egress.py", *NOT_A_SLACK_MESSAGE}


def test_the_receipt_line_and_the_slack_reply_render_the_message_from_the_home() -> None:
    receipts = _tree("teatree/forge_writes/receipts.py")
    replies = _tree("teatree/core/reply_transport.py")

    assert any(isinstance(node, ast.Attribute) and node.attr == "mrkdwn" for node in ast.walk(receipts))
    assert any(isinstance(node, ast.Name) and node.id == "landed_message" for node in ast.walk(replies))

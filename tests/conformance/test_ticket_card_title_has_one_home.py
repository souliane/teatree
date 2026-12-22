"""Every reader of a ticket's title goes through one home, which never shows a placeholder when a name is recorded."""

import ast
from collections.abc import Iterable

from tests.conformance._src_tree import every_src_module, spelling_sites

_HOME = "teatree/core/modelkit/ticket_card_title.py"
_HOME_FUNCTIONS = ("shown_ticket_title", "safe_ticket_card_title", "neutral_link_label", "recorded_pr_title")
#: Modules that read a ticket's title fields for a reader who is not an owner or an admin, or to store them.
_NOT_OWNER_TEXT = {
    "teatree/agent_sandbox/e2e_tenant.py": "an agent's customer evidence",
    "teatree/agent_sandbox/ref_prefetch.py": "an agent's prefetched context",
    "teatree/agents/core_rule_sites.py": "the text a decision model reads",
    "teatree/agents/decision_context.py": "the text a decision model reads",
    "teatree/agents/fleet_snapshot.py": "the coordinator's fleet context",
    "teatree/agents/prompt.py": "an agent prompt",
    "teatree/agents/ticket_short_description.py": "writes the short description",
    "teatree/backends/gitlab/issue_assignments.py": "writes the forge title",
    "teatree/backends/gitlab/sync_prs.py": "writes the forge title",
    "teatree/core/answering/work_item_filing.py": "writes the short description",
    "teatree/core/handover.py": "a hand-over to the next session",
    "teatree/core/intake/ticket_assessment_facts.py": "facts fenced for the assessing model",
    "teatree/core/intake/ticket_checkout.py": "a checkout description",
    "teatree/core/issue_title.py": "the issue title store",
    "teatree/core/management/commands/tasks_session_view.py": "a machine-readable task row",
    "teatree/core/management/commands/ticket_short_describe.py": "writes the short description",
    "teatree/core/models/ticket.py": "the ticket row",
    "teatree/core/models/ticket_introspection.py": "the ticket row",
    "teatree/loop/scanners/active_tickets.py": "backfills the short description",
    "teatree/loop/self_improve/actions.py": "writes the issue title",
    "teatree/loop/self_improve/repair_first.py": "a forge issue title",
    "teatree/mcp/serializers.py": "an agent tool's answer",
    "teatree/started_tickets/factory_branch.py": "a branch name",
}
#: Functions that read a title to classify or describe the work, never to name the ticket.
_NOT_A_NAME = {
    ("teatree/core/checking_report/status.py", "_lane_name"),
    ("teatree/core/intake/ticket_start_approval.py", "_start_card"),
}
#: Readers of the raw forge payload that never put it on owner text: the sync writing it and an agent prompt.
_RAW_PAYLOAD_READERS = {"teatree/backends/gitlab/sync_prs.py", "teatree/agents/prompt.py"}


def _called_name(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _is_field(node: ast.AST, *names: str) -> bool:
    return isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load) and node.attr in names


def _is_own_field(node: ast.AST) -> bool:
    """A row reading its own field: what filled the field is judged where the row is built."""
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self"


def _inside(nodes: Iterable[ast.AST]) -> set[int]:
    return {id(inner) for node in nodes for inner in ast.walk(node)}


def unrouted_title_reads(path: str, tree: ast.Module) -> list[str]:
    """Each read of a ticket's title in *tree* that does not hand the ticket's card description to the home."""
    home_calls = [
        node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called_name(node) in _HOME_FUNCTIONS
    ]
    handed = _inside(argument for call in home_calls for argument in (*call.args, *(k.value for k in call.keywords)))
    not_a_name = _inside(
        node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and (path, node.name) in _NOT_A_NAME
    )
    reads = [
        node
        for node in ast.walk(tree)
        if id(node) not in not_a_name
        and (
            (_is_field(node, "short_description") and not _is_own_field(node))
            or ((_is_field(node, "card_description") or _is_issue_title_key(node)) and id(node) not in handed)
        )
    ]
    return [f"{path}:{node.lineno}" for node in sorted(reads, key=lambda node: (node.lineno, node.col_offset))]


def _is_issue_title_key(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == "issue_title"


def _defines(tree: ast.Module, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == name:
            return True
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                return True
    return False


def _reads_title_key(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "title":
            return True
        if (
            isinstance(node, ast.Call)
            and _called_name(node) == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "title"
        ):
            return True
    return False


def test_no_owner_text_carries_a_title_placeholder() -> None:
    assert spelling_sites("no readable title") == []
    assert spelling_sites("untitled work") == [_HOME]


def test_the_home_functions_are_defined_once() -> None:
    for name in _HOME_FUNCTIONS:
        assert [path for path, tree in every_src_module() if _defines(tree, name)] == [_HOME], name


def test_owner_text_names_a_ticket_only_through_the_home() -> None:
    found = [
        read
        for path, tree in every_src_module()
        if path != _HOME and path not in _NOT_OWNER_TEXT and "/migrations/" not in path
        for read in unrouted_title_reads(path, tree)
    ]
    assert found == []


_PLANTED_WRITERS = """
def reply(backend, ticket):
    backend.post_reply(channel="C1", thread_ts="1.0", text=f"{ticket.short_description} is merged")

def label(ticket):
    return shown_ticket_title(ticket.short_description, ticket.extra)

def legacy(ticket):
    return ticket.extra.get("issue_title") or ticket.card_description

def routed(ticket):
    return shown_ticket_title(ticket.card_description, ticket.extra, url=ticket.issue_url)
"""


def test_a_planted_writer_that_names_a_ticket_outside_the_home_is_found() -> None:
    assert unrouted_title_reads("teatree/planted.py", ast.parse(_PLANTED_WRITERS)) == [
        "teatree/planted.py:3",
        "teatree/planted.py:6",
        "teatree/planted.py:9",
        "teatree/planted.py:9",
    ]


def test_only_the_home_reads_a_title_from_the_recorded_pull_requests() -> None:
    readers = {
        path
        for path, tree in every_src_module()
        if any(isinstance(node, ast.Constant) and node.value == "prs" for node in ast.walk(tree))
        and _reads_title_key(tree)
    }
    assert readers <= {_HOME, *_RAW_PAYLOAD_READERS}

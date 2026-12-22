"""The pending signal and worker claim share the ticket's dispatch eligibility."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_signal_and_claim_share_ticket_eligibility() -> None:
    tree = parsed_file(SRC_DIR / "loop/scanners/pending_tasks.py")
    nodes = list(ast.walk(tree))
    calls = {node.attr for node in nodes if isinstance(node, ast.Attribute)}
    assert {"claimable", "dispatchable_q"} <= calls
    lookups = {part for node in nodes if isinstance(node, ast.keyword) and node.arg for part in node.arg.split("__")}
    assert (calls | lookups).isdisjoint(
        {"in_flight_excluded_states", "state", "external_delivery", "not_before", "lease_expires_at"}
    )

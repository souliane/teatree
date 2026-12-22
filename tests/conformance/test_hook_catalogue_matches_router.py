"""The ``hook-gates`` block of ``hooks/CLAUDE.md`` lists exactly the router's handlers and gate policies."""

import re

from hooks.scripts import hook_router
from teatree.hooks.gate_escape import KNOWN_GATES, EscapePolicy, policy_for
from tests.conformance._src_tree import REPO_ROOT

_BLOCK = re.compile(r"<!-- BEGIN GENERATED: hook-gates -->\n(.*?)<!-- END GENERATED: hook-gates -->", re.DOTALL)


def _render() -> str:
    handlers = [
        f"| {event} | `{handler.__name__}` |" for event, chain in hook_router._HANDLERS.items() for handler in chain
    ]
    policies = [
        f"| `{gate}` | {policy} |"
        for policy in (EscapePolicy.NEVER, EscapePolicy.HUMAN_ONLY, EscapePolicy.AUDITED)
        for gate in sorted(gate for gate in KNOWN_GATES if policy_for(gate) is policy)
    ]
    return "\n".join(
        [
            "## Hook handlers",
            "",
            "| Event | Handler |",
            "| --- | --- |",
            *handlers,
            "",
            "## Gate policies",
            "",
            "| Gate | Policy |",
            "| --- | --- |",
            *policies,
            "",
        ]
    )


def test_the_hook_catalogue_matches_the_router_and_the_gate_policies() -> None:
    block = _BLOCK.search((REPO_ROOT / "hooks" / "CLAUDE.md").read_text(encoding="utf-8"))

    assert block is not None
    assert block.group(1) == _render(), f"replace the hook-gates block of hooks/CLAUDE.md with:\n{_render()}"

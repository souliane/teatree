"""The cold worker tick loads loop code without loading an agent SDK."""

import json
import subprocess
import sys

import pytest

_FORBIDDEN = ("claude_agent_sdk", "mcp", "openai", "pydantic_ai", "litellm", "anthropic")
# Only code needed to start a tick belongs in its import budget.
_MAX_TICK_IMPORT_MODULES = 2270
# Modules this branch adds that the tick has no use for; each is imported where it is called.
_OFF_THE_TICK = (
    "teatree.core.gates.merge_quality_gate",
    "teatree.core.gates.run_step_gate",
    "teatree.core.push.opening_wait",
    "teatree.quality.docs_scope",
    "teatree.quality.mutation",
    "teatree.quality.mutation_run",
    "teatree.agents.result_schema_answering",
    "teatree.core.modelkit.coordinator_action",
    "teatree.core.modelkit.testing_findings",
    "teatree.core.models.conversation_ticket",
    "teatree.core.models.task_testing_gate",
    "teatree.core.escalation.raise_card",
    "teatree.core.intake.resolve",
    "teatree.core.modelkit.card_subject",
    "teatree.core.models.owner_card_subject",
    "teatree.loop.owner_card_composer",
    "teatree.core.notify_question_drains",
    "teatree.provisioning.skill_tree",
    "teatree.backends.gitlab.approval_at_head",
    "teatree.backends.gitlab.forge_users",
    "teatree.core.review.branch_shipped",
    "teatree.core.runners",
    "teatree.core.runners.ship",
    "teatree.loop.scanners.board_reconcile_carried",
    "teatree.loop.ticket_steer",
    "teatree.agents.live_client",
    "teatree.core.intake.untrusted_fence",
    "teatree.skill_support.index",
    "teatree.skill_support.inventory",
    "teatree.core.question_heal",
    "teatree.core.gates.e2e_waiver",
    "teatree.core.owner_dm.question_ticket",
    "teatree.core.models.e2e_task_reason",
    "teatree.core.intake.repo_expansion",
    "teatree.core.review.held_head_round",
    "teatree.core.models.ticket_external_review",
    "teatree.core.push.pr_withheld",
    "teatree.utils.git_guard",
    "teatree.utils.write_credential",
    "teatree.core.worktree.stuck_pr_notice",
    "teatree.core.answering.linked_message",
    "teatree.core.verify_by_reread",
    "teatree.core.cleanup.artifact_eviction",
    "teatree.credential_inventory",
)
_PROBE = """
import json, sys
from teatree.utils.django_bootstrap import ensure_django
ensure_django()
import teatree.core.management.commands.loops_tick
import teatree.loop.tick
import teatree.loops.loop_table
roots = {roots!r}
print(json.dumps({{
    "count": len(sys.modules),
    "loaded": [root for root in roots if root in sys.modules],
    "limits_loaded": "teatree.llm.anthropic_limits" in sys.modules,
}}))
"""


def _tick_import_graph(roots: tuple[str, ...] = _FORBIDDEN) -> dict[str, object]:
    completed = subprocess.run(
        [sys.executable, "-c", _PROBE.format(roots=roots)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if completed.returncode:
        pytest.fail(f"cold tick import failed:\n{completed.stderr[-4000:]}")
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.mark.timeout(300)
def test_cold_tick_import_keeps_agent_sdks_out() -> None:
    graph = _tick_import_graph()

    assert graph["limits_loaded"] is True
    assert graph["loaded"] == []
    assert int(graph["count"]) <= _MAX_TICK_IMPORT_MODULES


def test_cold_tick_import_keeps_the_answering_schema_and_the_conversation_constant_out() -> None:
    assert _tick_import_graph(_OFF_THE_TICK)["loaded"] == []

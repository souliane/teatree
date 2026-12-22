"""``_build_options`` arms the sub-agent spawn ceiling on every agent dispatch.

Wiring it per-phase would need a phase list to keep in step with the delegation
grant; wiring it unconditionally cannot go stale — a phase that may not delegate
already carries ``Agent``/``Task`` in its disallow list, so the hook is inert there.
"""

from types import MethodType
from typing import cast

from claude_agent_sdk import ClaudeAgentOptions
from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.subagent_ceiling import SPAWN_TOOL_MATCHER, SUBAGENT_SPAWN_CEILING, SpawnCeiling
from teatree.core.models import Session, Task, Ticket


def _ceiling_of(options: ClaudeAgentOptions) -> SpawnCeiling:
    assert options.hooks is not None
    owners = [cast("MethodType", hook).__self__ for matcher in options.hooks["PreToolUse"] for hook in matcher.hooks]
    [ceiling] = [owner for owner in owners if isinstance(owner, SpawnCeiling)]
    return ceiling


class _Dispatch(TestCase):
    def _task(self, phase: str) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(ticket=ticket, session=session, phase=phase)


class TestBuildOptionsArmsTheCeiling(_Dispatch):
    def test_a_delegating_phase_gets_the_pretooluse_matcher(self) -> None:
        options = _build_options(self._task("coding"), "ctx", phase="coding", skills=[])
        assert options.hooks is not None
        assert [m.matcher for m in options.hooks["PreToolUse"]] == [SPAWN_TOOL_MATCHER]

    def test_a_non_delegating_phase_is_armed_too_so_no_phase_can_slip_past(self) -> None:
        options = _build_options(self._task("shipping"), "ctx", phase="shipping", skills=[])
        assert options.hooks is not None
        assert options.hooks["PreToolUse"]

    def test_each_dispatch_gets_its_own_counter(self) -> None:
        first = _build_options(self._task("coding"), "ctx", phase="coding", skills=[])
        second = _build_options(self._task("coding"), "ctx", phase="coding", skills=[])
        assert first.hooks is not None
        assert second.hooks is not None
        assert first.hooks["PreToolUse"][0].hooks[0] is not second.hooks["PreToolUse"][0].hooks[0]

    def test_a_delegating_phase_is_capped_at_twenty_spawns(self) -> None:
        assert SUBAGENT_SPAWN_CEILING == 20
        assert _ceiling_of(_build_options(self._task("coding"), "ctx", phase="coding", skills=[])).limit == 20

    def test_a_coordinating_run_is_exempt_from_the_ceiling(self) -> None:
        options = _build_options(self._task("coordinating"), "ctx", phase="coordinating", skills=[])

        assert _ceiling_of(options).enabled is False

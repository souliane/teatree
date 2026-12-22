from django.test import TestCase

from teatree.agents.coding_prompt import coding_opening
from teatree.agents.prompt import build_system_context
from teatree.core.modelkit.hold_the_line import HOLD_THE_LINE_TEXT
from teatree.core.models import Session, Task, Ticket

_FRAMING = "You are a TeaTree headless agent executing a task."
# What the rule says in the words an agent reads, so emptying or softening the constant turns this red.
_LITERAL_ELEMENTS = (
    "refuse",
    "two plain sentences",
    "quality risk",
    "fastest compliant route",
    "grant no one-off exceptions",
    "never switched off",
)


class TestHeadlessSystemContextHoldsTheLine(TestCase):
    def test_every_headless_agent_is_told_so_right_after_the_stable_framing(self) -> None:
        ticket = Ticket.objects.create()
        for phase in ("coding", "reviewing", "planning"):
            with self.subTest(phase=phase):
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

                context = build_system_context(task, skills=[])

                assert context.startswith("\n".join((*coding_opening(phase), _FRAMING, "", HOLD_THE_LINE_TEXT)))
                for element in _LITERAL_ELEMENTS:
                    assert element in context.lower(), element

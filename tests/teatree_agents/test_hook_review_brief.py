"""The reviewing brief spells the anti-vacuity block the recorder takes, in the patch and not in a helper module."""

import pytest

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import Session, Task, Ticket
from tests._merge_chain_fixtures import planned_ticket

SPELLED_BLOCK = (
    (
        "Return `anti_vacuity` with exactly these three keys and no others; "
        "a merge_safe maker review of shippable work cannot complete without it, while a `hold` owes none:"
    ),
    (
        '  "anti_vacuity": {"ac_coverage": "<one string: which change and which test covers each acceptance '
        'criterion>", "proven_tests": ["<path/to/test_file.py::TestClass::test_name>"], "no_new_tests": false}'
    ),
    (
        "`proven_tests` lists test-id STRINGS: each new or changed test that covers the change; "
        "no revert-and-rerun is required. Replace every <placeholder> with the real value."
    ),
    "The gate's refusal text and the `--proven-test` help still mention reverting the fix; none is required.",
    (
        "Only when the diff adds no regression test: an empty `proven_tests` with `no_new_tests` true. "
        "A block with an object in place of an id, or an empty list beside `no_new_tests` false, is refused."
    ),
    "Only those three keys are read: any other key is dropped and records nothing, so put each proof inside them.",
)


class TestHookReviewBrief:
    @pytest.mark.django_db
    def test_the_reviewing_brief_carries_the_six_anti_vacuity_lines_verbatim_and_in_order(self) -> None:
        ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        lines = list(phase_specific_lines(task, []))

        start = lines.index(SPELLED_BLOCK[0])
        assert tuple(lines[start : start + len(SPELLED_BLOCK)]) == SPELLED_BLOCK

from teatree.core.models.ticket import Ticket
from teatree.core.review.code_review_wording import LEGACY_NOTE_LABEL, note_headline, ticket_state_label


def test_the_note_headline_says_code_review_and_can_still_spell_the_old_one() -> None:
    assert note_headline("hold", "a" * 40) == f"**Code review: hold** at `{'a' * 12}`"
    assert note_headline("hold", "a" * 40, label=LEGACY_NOTE_LABEL) == f"**Self-review: hold** at `{'a' * 12}`"


def test_only_the_reviewed_state_is_shown_under_its_new_name() -> None:
    assert ticket_state_label(Ticket.State.SELF_REVIEWED) == "Code-reviewed"
    assert ticket_state_label(Ticket.State.CODED) == Ticket.State.CODED.label

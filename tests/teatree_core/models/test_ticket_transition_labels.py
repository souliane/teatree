"""Every ticket transition has its words, and the transition names have no second home."""

from teatree.core.management.commands._transition_names import ALLOWED_TRANSITION_NAMES
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_transition_labels import TICKET_TRANSITION_LABELS


def test_every_fsm_transition_of_a_ticket_has_a_label() -> None:
    field = Ticket._meta.get_field("state")
    fsm_names = {transition.name for transition in field.get_all_transitions(Ticket)}

    assert fsm_names - set(TICKET_TRANSITION_LABELS) == set()


def test_every_label_is_words_rather_than_the_method_name() -> None:
    not_words = {
        name: label
        for name, label in TICKET_TRANSITION_LABELS.items()
        if not label or "_" in label or label == name or not label[0].isupper()
    }

    assert not_words == {}


def test_the_cli_allow_list_is_the_labels_names_in_their_order() -> None:
    assert tuple(TICKET_TRANSITION_LABELS) == ALLOWED_TRANSITION_NAMES

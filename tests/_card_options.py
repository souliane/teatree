"""Assert the outcomes of a producer's actual choices in isolated transactions."""

from collections.abc import Callable

from django.db import transaction

from teatree.core.modelkit.card_option import CardOption
from teatree.core.models.deferred_question import DeferredQuestion


def check_offered_choices(card: DeferredQuestion, check: Callable[[str], None]) -> None:
    options = CardOption.parse_all(card.options_json)
    assert options
    for option in options:
        with transaction.atomic():
            check(option.label)
            transaction.set_rollback(True)
        card.refresh_from_db()

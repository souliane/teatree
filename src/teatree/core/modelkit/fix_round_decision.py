"""How many fix rounds a merge request spends before an admin is asked, and the answer that lets it spend more."""

from django.conf import settings

from teatree.core.modelkit.answer_text import option_label, stops_here
from teatree.core.modelkit.question_card import CardOption

DEFAULT_ROUND_BOUND = 3
KEEP_FIXING = "Keep fixing"
SMALLER_STEPS = "Smaller steps"
SPLIT_ONLY_FOR_SIZE = "Only if the findings are too large for one round:"


def round_bound() -> int:
    configured = getattr(settings, "OWN_MR_FIX_ROUNDS", DEFAULT_ROUND_BOUND)
    return max(1, configured) if type(configured) is int else DEFAULT_ROUND_BOUND


def keep_fixing_option(description: str) -> CardOption:
    return CardOption(KEEP_FIXING, description, recommended=True)


def smaller_steps_option(description: str) -> CardOption:
    """Splitting answers size only: the cause of a round without a commit is found first."""
    return CardOption(SMALLER_STEPS, f"{SPLIT_ONLY_FOR_SIZE} {description}")


def asks_for_smaller_steps(answer_text: str) -> bool:
    return " ".join(option_label(answer_text).casefold().split()) == SMALLER_STEPS.casefold()


def keeps_fixing(answer_text: str) -> bool:
    """Every answer but a stop keeps fixing: a typed "you fix it" and the older "Take over" both mean go on."""
    return not stops_here(answer_text)


def generation_suffix(kept_pk: int | None) -> str:
    """The marker suffix that gives the card asked after a Keep fixing answer a key of its own."""
    return "" if kept_pk is None else f":{kept_pk}"

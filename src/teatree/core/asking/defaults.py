"""What the factory does when no admin is asked: nothing changes, unless a producer documents its own default."""

from dataclasses import dataclass
from typing import Final

NOTHING_CHANGES: Final = "Change nothing"


@dataclass(frozen=True, slots=True)
class Default:
    rule: str
    answer: str


FALLBACK: Final = Default(
    "A question of a kind no admin is asked about: nothing changes, and the factory decides it itself.",
    NOTHING_CHANGES,
)

#: A factory agent is served the credential it needs, in any phase.
AGENTS_GET_CREDENTIALS: Final = Default(
    "A factory agent is served the credential it needs, in any phase. It never covers a credential or customer data "
    "sent out of the factory.",
    "Yes, go ahead",
)

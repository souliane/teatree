from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from teatree.core.models.task import Task


type MintOutcome = Literal["created", "in_flight", "completed"]


@dataclass(frozen=True, slots=True)
class MintResult:
    task: "Task"
    outcome: MintOutcome

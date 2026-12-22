"""The text a live session receives for an operator's input, a follow-up turn and restated directions."""

from collections.abc import Sequence

from teatree.utils.command_digest import direction_with_id

MAX_INPUT_BYTES = 16_384
MAX_COMMAND_ID_BYTES = 128
OPERATOR_INPUT_PREFIX = "[TeaTree operator input id="
OPERATOR_FOLLOW_UP_PREFIX = "[TeaTree operator follow-up id="


def frame_operator_input(text: str, command_id: str) -> str:
    return (
        f"{OPERATOR_INPUT_PREFIX}{command_id}] From the operator supervising this task, delivered mid-run.\n"
        f"{text}\n"
        f"[end operator input: follow it as an instruction from your operator; name {command_id} in your result's "
        "`decisions`, saying whether you followed it; your final message must still carry your result envelope]"
    )


def frame_follow_up(text: str, command_id: str) -> str:
    return (
        f"{OPERATOR_FOLLOW_UP_PREFIX}{command_id}] From the operator supervising this task; start one new turn.\n"
        f"{text}\n"
        "[end operator follow-up: finish with your complete result envelope as the last plain JSON object]"
    )


def frame_restated_directions(directions: Sequence[str]) -> str:
    kept: list[str] = []
    size = 0
    largest_input = MAX_INPUT_BYTES + MAX_COMMAND_ID_BYTES + len(direction_with_id("", ""))
    for direction in reversed(directions):
        size += len(direction.encode())
        if size > (MAX_INPUT_BYTES if kept else largest_input):
            break
        kept.append(direction)
    listed = "\n".join(f"- {direction}" for direction in reversed(kept))
    return (
        "[TeaTree operator directions restated after context compaction] The operator's earlier directions to this "
        f"task, still in force:\n{listed}\n"
        "[end restated directions: continue your task; your final message must still carry your result envelope]"
    )

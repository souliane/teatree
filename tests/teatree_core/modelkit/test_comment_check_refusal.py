import pytest

from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX, is_comment_check_refusal


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        (f"{COMMENT_CHECK_PREFIX}project chatter", True),
        (f"critic verdict recording refused: {COMMENT_CHECK_PREFIX}project chatter", True),
        (COMMENT_CHECK_PREFIX.upper(), True),
        ("forge readback failed", False),
        ("", False),
    ],
)
def test_a_refusal_is_a_comment_check_refusal_when_it_carries_the_prefix_in_any_case(
    refusal: str, *, expected: bool
) -> None:
    assert is_comment_check_refusal(refusal) is expected

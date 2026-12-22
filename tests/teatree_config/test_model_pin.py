import pytest

from teatree.config.model_pin import PINNED_GENERATION, pin_violation

UNPINNED = (
    ("claude-sonnet-5", "an unversioned id"),
    ("claude-sonnet", "a family with no version"),
    ("sonnet", "a bare alias"),
    ("opus[1m]", "a bare alias with a context suffix"),
    ("claude-sonnet-5-5-20261101", None),
    ("claude-fable-5-1", "another generation"),
    ("claude-sonnet-4-5", "an older generation"),
    ("claude-3-5-sonnet-20241022", "an old-style id that names no pinned version"),
)


def test_the_pinned_generation_is_five_five() -> None:
    assert PINNED_GENERATION == "5-5"


@pytest.mark.parametrize(("model", "why"), [row for row in UNPINNED if row[1] is not None], ids=lambda v: str(v)[:40])
def test_an_unpinned_claude_model_is_refused_with_the_reason(model: str, why: str) -> None:
    reason = pin_violation(model)

    assert reason is not None, why
    assert model in reason


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
        "claude-opus-5-5",
        "claude-sonnet-5-5-20261101",
        "claude-sonnet-5-5@high",
        "claude-sonnet-5-5[1m]",
        "anthropic/claude-sonnet-5.5",
        "openai/gpt-oss-120b",
        "gpt-5.4",
        "",
        None,
    ],
)
def test_a_pinned_inherited_or_non_claude_model_passes(model: str | None) -> None:
    assert pin_violation(model) is None

"""A snippet path stands for one id, so a finding points at its source and carries none of its text."""

import pytest

from teatree.core.modelkit.source_reference import source_reference, source_references


@pytest.mark.parametrize(
    ("path", "reference"),
    [
        ("slack-card/42", "card 42"),
        ("slack-dm/2026-11-17.jsonl", "direct messages of 2026-11-17"),
        ("slack-dm/2026-11-17", "direct messages of 2026-11-17"),
        ("/home/u/.claude/projects/p/memory/feedback_x.md", "memory feedback_x"),
        ("/home/u/.claude/projects/p/7f3a.jsonl", "session 7f3a"),
        ("/home/u/.claude/projects/p/7f3a/subagents/agent-a1.jsonl", "sub-agent agent-a1"),
        ("/home/u/.claude/projects/p/7f3a/tasks/b9.output", "task output b9"),
        ("/sessions/feedback_x.md", "feedback_x"),
    ],
)
def test_each_kind_of_source_has_one_reference(path: str, reference: str) -> None:
    assert source_reference(path) == reference


def test_several_sources_are_listed_once_each_in_order() -> None:
    paths = ["slack-card/42", "slack-card/7", "slack-card/42", " "]

    assert source_references(paths) == "card 42, card 7"

"""A run is built from recorded events in one place, so a replay and a fresh run cannot drift apart."""

import ast

from tests.conformance._src_tree import calling_sites, calls

_EXTRACTORS = ("extract_tool_calls", "extract_text_blocks", "extract_gate_events")
_BUILDER = ["teatree/eval/transcript.py"]


def test_only_the_transcript_module_turns_events_into_a_run() -> None:
    assert {name: calling_sites(name) for name in _EXTRACTORS} == dict.fromkeys(_EXTRACTORS, _BUILDER)


def test_a_second_builder_is_seen() -> None:
    planted = ast.parse("def run_from(raw):\n    return EvalRun(tool_calls=tuple(extract_tool_calls(parse(raw))))\n")

    assert calls(planted, "extract_tool_calls")

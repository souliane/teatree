"""The forge events that are never stored are declared once, read by the ingest entry point alone, and only wake."""

import ast
from importlib import import_module

from teatree.backends.gitlab.event_vocabulary import SUBSCRIBED
from teatree.core.intake.github_events import REACTION_WORDS
from teatree.core.intake.unstored_events import NEVER_STORED
from teatree.loop.scanners.event_reactions.router import reactions_for
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/intake/unstored_events.py"
_READER = "core/views/_webhook_persistence.py"
_NAMES = frozenset({"NEVER_STORED", "is_never_stored"})
HANDLING = import_module("teatree.loop.incoming_event_handling")
#: The reactions that touch the database alone, so the receiver, which holds no forge credential, can run them.
_WAKES_ONLY = frozenset({HANDLING.follow_pipeline, HANDLING.note_pipeline_delivery})


def _names_the_declaration(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id in _NAMES) or (isinstance(node, ast.alias) and node.name in _NAMES)
        for node in ast.walk(tree)
    )


def _actions(source: str, event_name: str) -> tuple[str, ...]:
    if source == "gitlab":
        return SUBSCRIBED[event_name]
    return tuple(action for event, action in REACTION_WORDS if event == event_name)


def test_the_declared_kinds_are_the_ci_statuses_of_both_forges() -> None:
    assert set(NEVER_STORED) == {("github", "check_suite"), ("gitlab", "pipeline")}
    assert all(reason.strip() for reason in NEVER_STORED.values())


def test_only_the_ingest_entry_point_reads_the_declaration() -> None:
    readers = {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _names_the_declaration(tree)}

    assert readers == {_HOME, _READER}


def test_a_second_reader_is_seen() -> None:
    assert _names_the_declaration(ast.parse("from x import is_never_stored\n"))
    assert _names_the_declaration(ast.parse("if kind in NEVER_STORED:\n    pass\n"))
    assert not _names_the_declaration(ast.parse("STORED = {}\n"))


def test_every_reaction_of_a_never_stored_kind_only_wakes() -> None:
    reached = {
        (source, event_name, action): {reaction.handle for reaction in reactions_for(source, event_name, action)}
        for source, event_name in NEVER_STORED
        for action in _actions(source, event_name)
    }

    assert reached
    assert {kind: handles - _WAKES_ONLY for kind, handles in reached.items() if handles - _WAKES_ONLY} == {}
    assert any(reached.values())

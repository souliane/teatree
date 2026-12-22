"""No owner card offers, or defaults to, parking started work, and none asks the owner to leave Slack.

A ticket is set aside only through ``blocked_step.blocked``, which saves its work on the forge, raises the card at once
and puts the ticket on the blocked-work list the admins are chased with. A card producer that words an option or a
silence line as a stop is a second, unguarded way to set work aside. The owner answers with a tap or a reply in Slack:
a card that sends them to a terminal, a dashboard page or a registry page leaves a step to them the factory must do.
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import parsed_file

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_PRODUCER_NAMES = frozenset({"CardOption", "QuestionCard", "BlockedStep"})
_PARKING = re.compile(
    r"stop here"
    r"|stays? (?:parked|held|stopped|stuck)"
    r"|(?:leave|keep) (?:it|them) (?:parked|held|stopped|blocked)"
    r"|\bleave it\b"
    r"|wait for a new version"
    r"|stop for good"
    r"|start nothing more"
    r"|do nothing more on",
    re.IGNORECASE,
)
_OUTSIDE_SLACK = re.compile(
    r"\bterminal\b|\bdashboard\b|registry page|\bt3 [a-z]+|\bssh\b|yourself|by hand|command line"
    r"|your (?:own )?(?:machine|laptop|shell|browser)",
    re.IGNORECASE,
)
_FAMILIES = (_PARKING, _OUTSIDE_SLACK)

#: Wording that is not about started work: (module under src/teatree, matched words) -> why it stays.
NOT_STARTED_WORK = {
    ("core/escalation/raise_card.py", "leave it parked"): "a ticket nobody has started: it is not wanted yet",
    ("loop/scanners/inert_gate_questions.py", "leave it"): "factory checks switched off: no ticket's work",
    ("loop/scanners/override_lift.py", "leave it"): "a job override of the presets: no ticket's work",
    ("loop/scanners/triage_cards.py", "leave it"): "an issue under triage that no ticket works on",
    ("ticket_intake/intake_refusal_notice.py", "leave it"): "an issue the intake refused: no ticket works on it",
}
#: Wording that names a step outside Slack but is not put to the owner: (module, matched words) -> why it stays.
NOT_OWNER_FACING = {
    (
        "core/management/commands/_questions_record_support.py",
        "yourself",
    ): "a refusal read by the agent recording a card",
    ("core/modelkit/owner_stop_misfits.py", "yourself"): "the agent's own process, in a refusal the agent reads",
    ("box_probe/critical_workflows.py", "dashboard"): "a health row of an instance without a chat, not a card",
    ("agents/coordinator_answer_contract.py", "yourself"): "an instruction to the coordinator agent",
    ("core/modelkit/owner_stop_misfits.py", "leave it"): "a pattern the stop classifier reads, not a card option",
    ("smoke/smoke_followup.py", "by hand"): "the remedy line of a scored ticket, not an option of a card",
}
#: Wording of started work or of a step outside Slack still to convert; it only shrinks.
NOT_CONVERTED: dict[tuple[str, str], str] = {}


def _docstring_nodes(tree: ast.Module) -> set[int]:
    owners = (
        tree,
        *(n for n in ast.walk(tree) if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)),
    )
    ids = set()
    for owner in owners:
        first = owner.body[0] if owner.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            ids.add(id(first.value))
    return ids


def _strings(node: ast.AST) -> Iterator[str]:
    for part in ast.walk(node):
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            yield part.value


def _constants(trees: dict[str, ast.Module]) -> dict[str, set[str]]:
    """Every module-level string constant by name, so an imported label such as STOP_HERE is read as its words."""
    found: dict[str, set[str]] = {}
    for tree in trees.values():
        for statement in tree.body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target, value = statement.targets[0], statement.value
                names = target.elts if isinstance(target, ast.Tuple) else [target]
                values = value.elts if isinstance(value, ast.Tuple) else [value]
                for name, item in zip(names, values, strict=False):
                    if isinstance(name, ast.Name) and isinstance(item, ast.Constant) and isinstance(item.value, str):
                        found.setdefault(name.id, set()).add(item.value)
    return found


def _is_producer(tree: ast.Module) -> bool:
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    return bool(imported & _PRODUCER_NAMES)


def offences(trees: dict[str, ast.Module]) -> set[tuple[str, str]]:
    """``(module, matched words)`` for every parking phrase a card producer words, by option or by silence line."""
    constants = _constants(trees)
    found = set()
    for module, tree in trees.items():
        if not _is_producer(tree):
            continue
        docstrings = _docstring_nodes(tree)
        texts = [
            part.value
            for part in ast.walk(tree)
            if isinstance(part, ast.Constant) and isinstance(part.value, str) and id(part) not in docstrings
        ]
        for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
            if getattr(call.func, "id", "") == "CardOption":
                for part in ast.walk(call):
                    if isinstance(part, ast.Name | ast.Attribute):
                        texts.extend(constants.get(part.id if isinstance(part, ast.Name) else part.attr, ()))
        found.update(
            (module, match.group(0).lower()) for text in texts for family in _FAMILIES if (match := family.search(text))
        )
    return found


def _src_trees() -> dict[str, ast.Module]:
    return {path.relative_to(SRC).as_posix(): parsed_file(path) for path in sorted(SRC.rglob("*.py"))}


def test_no_card_producer_words_a_stop_beyond_the_listed_exceptions() -> None:
    found = offences(_src_trees())

    assert found - set(NOT_STARTED_WORK) - set(NOT_OWNER_FACING) - set(NOT_CONVERTED) == set()


def test_the_exception_lists_name_only_wording_that_still_exists() -> None:
    found = offences(_src_trees())

    assert (set(NOT_STARTED_WORK) | set(NOT_OWNER_FACING) | set(NOT_CONVERTED)) - found == set()


def _planted(source: str, **modules: str) -> set[tuple[str, str]]:
    trees = {"producer.py": ast.parse(source), **{name: ast.parse(text) for name, text in modules.items()}}
    return offences(trees)


def test_the_scan_refuses_a_stop_option_a_stop_silence_line_and_an_imported_stop_label() -> None:
    header = "from teatree.core.modelkit.question_card import CardOption, QuestionCard\n"
    option = header + 'OPTIONS = (CardOption("Stop here", "I start nothing."),)\n'
    silence = header + 'CARD = QuestionCard(if_unanswered="Until you answer this ticket stays parked.")\n'
    imported = header + "from labels import STOP\nOPTIONS = (CardOption(STOP, 'x'),)\n"
    table = header + 'SHOWN = {"hold": ("keep it stopped", "leave the step stopped")}\n'

    assert _planted(option) == {("producer.py", "stop here")}
    assert _planted(silence) == {("producer.py", "stays parked")}
    assert _planted(imported, **{"labels.py": 'STOP = "Stop here"\n'}) == {("producer.py", "stop here")}
    assert _planted(table) == {("producer.py", "keep it stopped")}


def test_the_scan_refuses_an_option_that_sends_the_owner_to_a_terminal_a_page_or_a_registry() -> None:
    header = "from teatree.core.modelkit.question_card import CardOption\n"
    terminal = header + 'OPTIONS = (CardOption("Record it", "Record one from your terminal."),)\n'
    registry = header + 'OPTIONS = (CardOption("Register", "Add the person on the operator registry page."),)\n'
    paste = header + 'OPTIONS = (CardOption("Paste", "Paste the text yourself."),)\n'

    assert _planted(terminal) == {("producer.py", "terminal")}
    assert _planted(registry) == {("producer.py", "registry page")}
    assert _planted(paste) == {("producer.py", "yourself")}


def test_the_scan_is_red_on_each_stop_a_card_once_offered_or_defaulted_to() -> None:
    header = "from teatree.core.modelkit.question_card import CardOption, QuestionCard\n"
    answer_text = (
        header + "from teatree.core.modelkit import answer_text\nOPTIONS = (CardOption(answer_text.STOP_HERE, 'x'),)\n"
    )
    smoke_leave = header + 'LEAVE = CardOption("Leave it", "Nothing changes now.")\n'
    smoke_stuck = (
        header + 'LEAVE = CardOption("Wait", "Nothing changes, and the run stays stuck until someone acts.")\n'
    )
    renamed = header + 'LEAVE = CardOption("Wait for a new version", "Start no critic now.")\n'
    silence = header + 'CARD = QuestionCard(if_unanswered="The merge request stays held and no critic starts.")\n'

    assert _planted(answer_text, **{"modelkit/answer_text.py": 'STOP_HERE = "Stop here"\n'}) == {
        ("producer.py", "stop here")
    }
    assert _planted(smoke_leave) == {("producer.py", "leave it")}
    assert _planted(smoke_stuck) == {("producer.py", "stays stuck")}
    assert _planted(renamed) == {("producer.py", "wait for a new version")}
    assert _planted(silence) == {("producer.py", "stays held")}


def test_the_scan_passes_options_that_go_on_and_a_stop_word_outside_a_card_producer() -> None:
    header = "from teatree.core.modelkit.question_card import CardOption\n"
    going_on = header + 'OPTIONS = (CardOption("Keep fixing", "I start another round."),)\n'

    assert _planted(going_on) == set()
    assert _planted('NOTE = "Stop here"\n') == set()


def test_machine_identifiers_in_a_card_reader_are_not_owner_instructions() -> None:
    source = 'from teatree.core.modelkit.question_card import QuestionCard\nCHECKS = (("subject_terminal", inspect),)\n'

    assert _planted(source) == set()
    assert _planted(source + 'OPTIONS = "Read it from your terminal."\n') == {("producer.py", "terminal")}

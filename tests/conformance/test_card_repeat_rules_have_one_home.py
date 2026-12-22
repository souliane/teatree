"""Whether an earlier answer or an open card holds a new card back is decided in ``core/answering`` alone."""

import ast
from collections.abc import Callable
from pathlib import Path

from teatree.core.modelkit.text_words import GENERIC_STOP_WORDS
from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files, walk_nodes

_HOME = "core/answering/earlier_answers.py"
_COPIED = 4


def _name(call: ast.Call) -> str:
    return call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")


def _calling(root: Path, wanted: Callable[[ast.Call], bool]) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in walk_nodes(parsed_file(path))
        if isinstance(node, ast.Call) and wanted(node)
    }


def _windowed_read(call: ast.Call) -> bool:
    return _name(call) == "owner_answers_on_ticket" and any(keyword.arg == "since" for keyword in call.keywords)


def test_both_ways_an_agent_asks_an_admin_go_through_the_one_check() -> None:
    assert _calling(SRC_DIR, lambda call: _name(call) == "earlier_answer_problem") == {
        "agents/attempt_recorder.py",
        "core/management/commands/_questions_record_support.py",
    }


def test_a_planning_card_waits_for_its_tickets_open_one_in_the_one_record_seam() -> None:
    assert _calling(SRC_DIR, lambda call: _name(call) == "open_planning_card_problem") == {
        "core/models/deferred_question.py"
    }


def test_both_subject_matchers_take_their_words_from_the_one_distinctive_rule() -> None:
    assert _calling(SRC_DIR, lambda call: _name(call) == "distinctive_words") == {
        "core/answering/earlier_answers.py",
        "loops/dream/compliance_attribution.py",
    }


def _generic_stop_sets(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in walk_nodes(parsed_file(path))
        if isinstance(node, ast.Set)
        and len({item.value for item in node.elts if isinstance(item, ast.Constant)} & GENERIC_STOP_WORDS) >= _COPIED
    }


def test_no_new_stop_word_list_repeats_the_generic_words() -> None:
    assert _generic_stop_sets(SRC_DIR) <= {
        "core/modelkit/text_words.py",
        "loops/dream/cross_link.py",
        "loops/dream/recall.py",
    }


def test_the_scan_sees_a_copied_stop_word_list(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text(
        'STOP = frozenset({"about", "again", "never", "should", "their"})\n', encoding="utf-8"
    )
    (tmp_path / "short.py").write_text('STOP = frozenset({"about", "again"})\n', encoding="utf-8")

    assert _generic_stop_sets(tmp_path) == {"copy.py"}


def test_only_the_home_reads_answers_by_age_or_across_tickets() -> None:
    assert _calling(SRC_DIR, _windowed_read) <= {_HOME}
    assert _calling(SRC_DIR, lambda call: _name(call) == "owner_channel_answers") == {
        _HOME,
        "core/models/question_actions.py",
    }


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("rows = Q.objects.owner_answers_on_ticket(1, k, since=s)\n", encoding="utf-8")
    (tmp_path / "plain.py").write_text("rows = Q.objects.owner_answers_on_ticket(1, k)\n", encoding="utf-8")

    assert _calling(tmp_path, _windowed_read) == {"second.py"}


def _decision_lists(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in walk_nodes(parsed_file(path))
        if isinstance(node, ast.comprehension) and getattr(node.iter, "id", "") == "AdminDecision"
    }


def test_the_design_kinds_are_listed_in_one_place() -> None:
    assert _decision_lists(SRC_DIR) == {"core/modelkit/owner_decision.py"}


def test_the_scan_sees_a_second_list_of_decisions(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text("design = [kind for kind in AdminDecision if kind.value]\n", encoding="utf-8")
    (tmp_path / "plain.py").write_text("design = [kind for kind in DESIGN_DECISIONS]\n", encoding="utf-8")

    assert _decision_lists(tmp_path) == {"copy.py"}


def test_only_the_decision_sources_and_the_repeat_guard_read_the_answers_of_a_ticket() -> None:
    assert _calling(SRC_DIR, lambda call: _name(call) == "owner_answers_on_ticket") == {
        "core/answering/decision_sources.py",
        "core/answering/earlier_answers.py",
    }


def _sends_an_owner_question(call: ast.Call) -> bool:
    return any(
        keyword.arg == "audience"
        and isinstance(keyword.value, ast.Attribute)
        and keyword.value.attr == "ADMIN_QUESTION"
        and getattr(keyword.value.value, "id", "") == "NotifyAudience"
        for keyword in call.keywords
    )


def test_every_owner_question_is_sent_by_the_one_card_sender_that_adds_the_mention() -> None:
    assert _calling(SRC_DIR, _sends_an_owner_question) == {"core/owner_dm/card_send.py"}


def test_the_scan_sees_a_second_card_sender(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "notify_user_outcome(text, kind=k, idempotency_key=i, audience=NotifyAudience.ADMIN_QUESTION)\n",
        encoding="utf-8",
    )
    (tmp_path / "other.py").write_text(
        "notify_user_outcome(text, kind=k, idempotency_key=i, audience=NotifyAudience.ADMIN_ESCALATION)\n",
        encoding="utf-8",
    )

    assert _calling(tmp_path, _sends_an_owner_question) == {"second.py"}

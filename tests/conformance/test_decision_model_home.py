"""The decision settings and chat transport have one home in ``agents/decision.py``.

``teatree.config`` declares and classifies the two settings and reads neither.

Every closed-choice site reaches a model through ``agents.judge.judge``, so none of them imports the one-shot turn
itself; a second reader of the settings or a direct turn would let one site decide differently from the others. The
LLM side is whatever harness the instance runs, reached through the one-shot turn, so the decision path names none.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from teatree.agents.core_rule_sites import OBSERVERS
from teatree.agents.decision import KINDS, Kind, ModelView, Writer
from teatree.ops.management.commands.decision_model import QUESTIONS
from tests.conformance._src_tree import every_src_module

_SRC = Path(__file__).resolve().parents[2] / "src"
_HOME = "teatree/agents/decision.py"
_SETTINGS_DECLARATIONS = "teatree/config/"
_SETTINGS = frozenset({"decision_model", "decision_model_url", "decision_model_name"})
_HOME_ONLY_STRINGS = frozenset(
    {"decision_model_url", "decision_model_name", "decision-model/api-key", "decision-model/account-id"}
)
# Their answer is text the model writes, not a choice among options, so they run the turn themselves.
_WRITES_TEXT = frozenset(
    {
        "teatree/agents/ticket_short_description.py",
        "teatree/loop/owner_card_composer.py",
        "teatree/loop/slack_answer/coordinator_quick_answer.py",
        "teatree/loop/slack_answer/simple_answer.py",
        "teatree/loops/dream/sdk_distiller.py",
        "teatree/loops/dream/sdk_eval_synthesizer.py",
    }
)
_TURNS = frozenset({"run_one_shot", "run_one_shot_strict"})
_DECISION_PATH = (
    "teatree/agents/judge.py",
    "teatree/agents/one_shot_spec.py",
    "teatree/core/telemetry/decision_record.py",
    "teatree/ops/management/commands/decision_model.py",
)
_CHAT_TRANSPORT_USERS = {"teatree/agents/harness.py", "teatree/eval/pydantic_ai_runner.py"}
_DECISION_TRANSPORT_USERS = {"teatree/agents/judge.py", "teatree/ops/management/commands/decision_model.py"}
_VENDORS = ("claude", "anthropic", "pydantic", "openai")


def _modules() -> Iterator[tuple[str, ast.Module]]:
    return ((module, tree) for module, tree in every_src_module() if module.startswith("teatree/"))


def test_the_settings_are_read_and_the_endpoint_named_only_in_the_home() -> None:
    found = {
        (module, node.lineno)
        for module, tree in _modules()
        if module != _HOME and not module.startswith(_SETTINGS_DECLARATIONS)
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr in _SETTINGS)
        or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and (node.value in _HOME_ONLY_STRINGS or node.value.endswith("/chat/completions"))
        )
    }

    assert found == set()


def test_only_the_harnesses_build_chat_models() -> None:
    assert _referencing_modules({"OpenAIChatModel"}) == _CHAT_TRANSPORT_USERS


def test_only_the_judge_and_offline_command_use_the_decision_transport() -> None:
    assert _referencing_modules({"ask_model"}) == _DECISION_TRANSPORT_USERS


def test_only_the_entry_point_and_the_text_writers_run_a_turn() -> None:
    assert _referencing_modules(_TURNS) == {"teatree/agents/judge.py", *_WRITES_TEXT}


def test_the_window_is_counted_only_in_the_home() -> None:
    assert _referencing_modules({"MAX_INPUT_TOKENS"}) == set()


def _referencing_modules(symbols: set[str] | frozenset[str]) -> set[str]:
    return {
        module
        for module, tree in _modules()
        for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and any(alias.name in symbols for alias in node.names))
        or (isinstance(node, ast.Attribute) and node.attr in symbols)
    }


def test_the_decision_callers_and_record_name_no_model_vendor() -> None:
    named = {
        (module, vendor)
        for module in _DECISION_PATH
        for vendor in _VENDORS
        if vendor in (_SRC / module).read_text(encoding="utf-8").lower()
    }

    assert named == set()


_SAMPLE_CASES = {
    Kind.OPTION: {
        "question": "The nightly job failed twice. Run it again?",
        "options": [
            {"label": "run again", "description": "Start the job once more."},
            {"label": "keep it off", "description": "Leave it.", "recommended": True},
        ],
        "reply": "leave it for now",
    },
    Kind.SETTLES: {"question": "Which branch should the hotfix target?", "reply": "thanks"},
    Kind.INTENT: {"reply": "the staging box restarted overnight"},
    Kind.TICKET_WANTED: {"facts": {"ticket": {"issue": {"title": "Nightly export stops halfway"}}}},
    Kind.E2E_NEED: {"changes": {"apps/x/src/app/trim.guard.ts": "-  return value\n+  return value.trim()\n"}},
    Kind.WORK_DISPOSITION: {"evidence": "EVIDENCE\n{}\n\nDIFF OF THE PATHS NOT IDENTICAL ON TARGET\n"},
}
_ASKED = {kind: QUESTIONS[kind](case) for kind, case in _SAMPLE_CASES.items()}
# A rule decides these; the model is asked beside it at its one site.
_RULE_SITES = {
    Kind.STANDING_RULE: "teatree/agents/standing_rules.py",
    Kind.EVENT_INTENT: "teatree/loop/scanners/incoming_events.py",
    Kind.MERGE_ORDER: "teatree/loop/owner_grant_recorder.py",
    Kind.TICKET_KIND: "teatree/agents/core_rule_sites.py",
    Kind.FAILURE_FAMILY: "teatree/agents/core_rule_sites.py",
    Kind.ON_BEHALF_ORDER: "teatree/loop/owner_grant_recorder.py",
    Kind.COMMENT_EVIDENCE_CLAIM: "teatree/agents/core_rule_sites.py",
    Kind.COMMENT_CHATTER: "teatree/agents/core_rule_sites.py",
    Kind.COMMENT_GENERAL_INLINE: "teatree/agents/core_rule_sites.py",
    Kind.COMMENT_BLOCKER_DEFERRED: "teatree/agents/core_rule_sites.py",
    Kind.COMMENT_MACHINERY: "teatree/agents/core_rule_sites.py",
    Kind.COMPLETION_CLAIM: "teatree/agents/core_rule_sites.py",
    Kind.ACCEPTANCE_CRITERION: "teatree/agents/core_rule_sites.py",
    Kind.TASK_GOAL: "teatree/agents/core_rule_sites.py",
    Kind.OWNER_WORDS: "teatree/agents/core_rule_sites.py",
    Kind.FINDING_RATIONALE: "teatree/agents/core_rule_sites.py",
    Kind.BACKLOG_TRIAGE: "teatree/agents/agent_verdict_sites.py",
    Kind.TICKET_START: "teatree/agents/agent_verdict_sites.py",
    Kind.REPEAT_WORK_DELIVERED: "teatree/agents/agent_verdict_sites.py",
    Kind.EVAL_CRITERION: "teatree/agents/agent_verdict_sites.py",
    Kind.CRITIC_ITEM: "teatree/agents/agent_verdict_sites.py",
    Kind.CARD_PRECEDENT: "teatree/agents/core_rule_sites.py",
    Kind.EXECUTION_TIER: "teatree/agents/core_rule_sites.py",
    Kind.SHELL_PERMISSION: "teatree/agents/core_rule_sites.py",
}


def test_every_kind_the_model_is_asked_has_one_builder_the_compare_command_shares() -> None:
    asked = {kind for kind, policy in KINDS.items() if policy.asked}

    assert set(QUESTIONS) == set(_SAMPLE_CASES) == asked - set(_RULE_SITES)
    assert all(question.kind is kind for kind, question in _ASKED.items())


def _imports_observe(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "teatree.agents.judge"
        and any(alias.name == "observe" for alias in node.names)
        for node in ast.walk(tree)
    )


def test_every_kind_a_rule_decides_is_asked_beside_it_at_its_one_site() -> None:
    observed = {
        (node.args[0].attr, module)
        for module, tree in _modules()
        if _imports_observe(tree)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "observe"
        and node.args
        and isinstance(node.args[0], ast.Attribute)
    }

    assert observed == {(kind.name, module) for kind, module in _RULE_SITES.items()}


def test_every_rule_site_core_names_has_its_one_observer() -> None:
    named = {
        node.args[0].value
        for _module, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Call)
        and isinstance(node.func.func, ast.Name)
        and node.func.func.id == "get_resolver"
        and [ast.dump(arg) for arg in node.func.args] == [ast.dump(ast.Name("RULE_DECIDED"))]
        and node.args
        and isinstance(node.args[0], ast.Constant)
    }

    assert named == set(OBSERVERS)


# The option reader's instruction is the decision model's own: it reads the whole record, the language model a card.
_OWN_INSTRUCTIONS = frozenset({Kind.OPTION})


@pytest.mark.parametrize("kind", sorted(_ASKED))
def test_both_backends_read_one_wording_of_each_rule(kind: Kind) -> None:
    question = _ASKED[kind]
    assert question.model is not None
    told = f"{question.spec.system_prompt}\n{question.prompt}"
    rules = question.model.instructions.split("? ", 1)[1]

    assert kind in _OWN_INSTRUCTIONS or rules in told
    assert [meaning for meaning in question.model.criteria.values() if meaning not in told] == []


def test_every_view_the_model_reads_is_assembled_by_the_context_home() -> None:
    built = {
        module
        for module, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "ModelView")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "ModelView")
        )
    }

    assert built == {"teatree/agents/decision_context.py"}


# Only these name a writer whose words may leave; every other site derives it through ``written_by``.
_WRITER_HOMES = {"teatree/agents/decision_context.py", "teatree/agents/rule_questions.py"}
_LEAVING = {writer.name for writer in Writer if writer is not Writer.OTHERS}


def test_a_view_says_whose_words_it_carries_and_carries_others_by_default() -> None:
    assert ModelView.__dataclass_fields__["writer"].default is Writer.OTHERS


def test_only_the_context_homes_name_a_writer_whose_words_may_leave() -> None:
    named = {
        module
        for module, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in _LEAVING
        and isinstance(node.value, ast.Name)
        and node.value.id == "Writer"
    }

    assert named == _WRITER_HOMES


def test_the_one_client_withholds_words_others_wrote_and_any_credential_before_anything_else() -> None:
    tree = next(tree for module, tree in _modules() if module == _HOME)
    (client,) = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == "ask_model"]
    body = [node for node in client.body if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]
    first = body[0]

    assert isinstance(first, ast.If)
    assert ast.unparse(first.test) == "not view.leaves or view.shows_credential"
    assert ast.unparse(first.body[0]) == "return ModelAnswer(error=ModelError.WITHHELD)"


def test_a_request_is_sent_only_through_the_one_client_and_its_every_text_is_scrubbed_there() -> None:
    tree = next(tree for module, tree in _modules() if module == _HOME)
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}
    calls = {
        name: {ast.unparse(node) for node in ast.walk(body) if isinstance(node, ast.Call)}
        for name, body in functions.items()
    }

    def callers(name: str) -> set[str]:
        return {caller for caller, made in calls.items() if any(call.startswith(f"{name}(") for call in made)}

    assert {name: callers(name) for name in ("_post", "_answer", "_request", "_criteria", "scrub")} == {
        "_post": {"_answer"},
        "_answer": {"ask_model"},
        "_request": {"_answer"},
        "_criteria": {"_answer", "room"},
        "scrub": {"_request", "_criteria"},
    }
    assert {"_text(scrub(view.state))", "_text(scrub(view.instructions))"} <= calls["_request"]
    private = {"_post", "_answer", "_request", "_text"}
    assert {
        module
        for module, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module == "teatree.agents.decision"
        and any(alias.name in private for alias in node.names)
    } == set()

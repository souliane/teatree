"""Who made a call or an answer is resolved by ``person_key`` and entered at its three sign-in boundaries only."""

import ast
from functools import cache
from pathlib import Path

from django.apps import apps

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.operator_identity import PersonAttributedModel
from tests.conformance._src_tree import SRC_DIR, src_modules

_ENTERS_THE_VERIFIED_IDENTITY = {"mcp/server.py", "dash/views/inbox.py", "loop/question_binding.py"}
_STAMPS_THE_PERSON = "core/models/operator_identity.py"
_RESOLVE_BY_PERSON_KEY = {"mcp/sign_in.py", _STAMPS_THE_PERSON}
_COMPARES_TWO_SIGN_INS = {"core/answering/card_authority.py", "cli/review/operator_target.py"}
_ASKS_WHO_MAY_ANSWER = {"mcp/access.py", "loop/question_binding.py"}
_RECORDS_AN_ANSWER = {"loop/owner_card_answer.py", "loop/question_binding.py"}


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _root_name(expression: ast.expr) -> str:
    while isinstance(expression, (ast.Attribute, ast.Call, ast.Subscript)):
        expression = expression.value if not isinstance(expression, ast.Call) else expression.func
    return expression.id if isinstance(expression, ast.Name) else ""


def _calls_to(tree: ast.Module, name: str) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called_name(node) == name]


@cache
def _attributed_audits() -> frozenset[str]:
    return frozenset(model.__name__ for model in apps.get_models() if issubclass(model, PersonAttributedModel))


def _passes_a_person_to_an_audit(tree: ast.Module) -> bool:
    audits = _attributed_audits()
    return any(
        keyword.arg == "person"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _root_name(node.func) in audits
        for keyword in node.keywords
    )


def _assigns_a_person(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "person" and isinstance(node.ctx, ast.Store)
        for node in ast.walk(tree)
    )


def _filters_operator_identity(tree: ast.Module) -> bool:
    return any(
        _root_name(call.func) == "OperatorIdentity"
        for call in _calls_to(tree, "filter")
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Attribute)
    )


def _reads_the_requester(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Attribute) and node.attr == "requested_by" and isinstance(node.ctx, ast.Load)
        for node in ast.walk(tree)
    )


def _relative(path: Path) -> str:
    return str(path.relative_to(SRC_DIR))


def test_the_verified_identity_is_entered_by_the_mcp_call_the_dashboard_answer_and_the_slack_answer_alone() -> None:
    entered = {_relative(path) for path, tree in src_modules() if _calls_to(tree, "verified_identity")}

    assert entered == _ENTERS_THE_VERIFIED_IDENTITY


def test_the_answer_the_merge_and_the_on_behalf_post_are_the_audits_that_name_a_person() -> None:
    assert _attributed_audits() == frozenset({"DeferredQuestionAudit", "MergeAudit", "OnBehalfAudit"})


def test_only_the_attribution_base_stamps_a_person() -> None:
    stampers = {
        _relative(path) for path, tree in src_modules() if _passes_a_person_to_an_audit(tree) or _assigns_a_person(tree)
    }

    assert stampers == {_STAMPS_THE_PERSON}


def test_the_sign_in_the_ownership_check_and_the_audit_resolve_the_person_through_the_one_home() -> None:
    resolvers = {_relative(path) for path, tree in src_modules() if _calls_to(tree, "person_key")}

    assert resolvers >= _RESOLVE_BY_PERSON_KEY


def test_the_sign_in_runs_no_identity_query_of_its_own() -> None:
    sign_in = ast.parse((SRC_DIR / "mcp/sign_in.py").read_text(encoding="utf-8"))

    assert not _filters_operator_identity(sign_in)


def test_two_sign_ins_are_compared_as_one_person_by_the_card_authority_and_the_approval_consent() -> None:
    comparers = {_relative(path) for path, tree in src_modules() if _calls_to(tree, "same_person")}

    assert comparers == _COMPARES_TWO_SIGN_INS


def test_the_mcp_server_and_the_slack_reply_both_ask_the_card_authority_who_may_answer() -> None:
    askers = {_relative(path) for path, tree in src_modules() if _calls_to(tree, "card_answer_refusal")}

    assert askers >= _ASKS_WHO_MAY_ANSWER


def test_an_answer_is_recorded_under_its_provenance_by_the_one_function_both_surfaces_call() -> None:
    recorders = {_relative(path) for path, tree in src_modules() if _calls_to(tree, "answer_provenance")}

    assert recorders == _RECORDS_AN_ANSWER
    assert DeferredQuestion.ResolvedVia.PERSON not in DeferredQuestion.OWNER_CHANNELS


def test_no_module_of_the_mcp_server_reads_the_ticket_requester_itself() -> None:
    readers = {
        _relative(path)
        for path, tree in src_modules()
        if _relative(path).startswith("mcp/") and _reads_the_requester(tree)
    }

    assert readers == set()


def test_the_scans_see_each_violation_in_a_planted_module() -> None:
    entering = ast.parse("with verified_identity(key):\n    pass\n")
    passing = ast.parse("DeferredQuestionAudit.objects.create(question=q, person=key)\n")
    assigning = ast.parse("audit.person = key\n")
    filtering = ast.parse("OperatorIdentity.objects.filter(platform='google')\n")
    reading = ast.parse("mine = ticket.requested_by == caller.key\n")

    assert _calls_to(entering, "verified_identity")
    assert _passes_a_person_to_an_audit(passing)
    assert _assigns_a_person(assigning)
    assert _filters_operator_identity(filtering)
    assert _reads_the_requester(reading)
    assert not _reads_the_requester(ast.parse("ticket.requested_by = key\n"))
    assert not _filters_operator_identity(ast.parse("Ticket.objects.filter(pk=1)\n"))

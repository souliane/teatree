"""Every kind of owner card, classed: one the server settles from facts it reads, or a real owner decision.

A card whose answer the server can read with certainty is never raised: its kind names the server path that settles
it and the story test that proves no card appears. Every other kind names the one place that builds its card and the
decision it passes. ``tests/conformance/test_every_owner_card_has_a_class.py`` holds the code to this table.
"""

from dataclasses import dataclass
from enum import StrEnum


class CardClass(StrEnum):
    SERVER_SETTLES = "server settles"
    OWNER_DECIDES = "owner decides"


@dataclass(frozen=True, slots=True)
class OwnerCardKind:
    name: str
    card_class: CardClass
    reason: str
    #: ``<path under src/teatree>:<function>`` that builds the card, and the ``decision`` it passes there.
    site: str = ""
    decision: str = ""
    #: ``<path under src/teatree>:<function, method or table>`` that settles the card.
    settled_by: str = ""
    pinned_by: str = ""


def _owner(site: str, decision: str, reason: str) -> OwnerCardKind:
    return OwnerCardKind(site, CardClass.OWNER_DECIDES, reason, site=site, decision=decision)


def _server(name: str, reason: str, *, settled_by: str, pinned_by: str) -> OwnerCardKind:
    return OwnerCardKind(name, CardClass.SERVER_SETTLES, reason, settled_by=settled_by, pinned_by=pinned_by)


_PUBLIC_POST = "AdminDecision.PUBLIC_POST"
_PRODUCT_SCOPE = "AdminDecision.PRODUCT_SCOPE"
_ARCHITECTURE = "AdminDecision.ARCHITECTURE"
_IRREVERSIBLE = "AdminDecision.IRREVERSIBLE"
#: The decision of a card an agent's result envelope names, built by ``QuestionCard.from_envelope``.
AGENT_ENVELOPE_DECISION = "the agent's result envelope"

OWNER_CARD_KINDS: tuple[OwnerCardKind, ...] = (
    _server(
        "a merge a person made on the forge",
        "The forge reports each merged request, its commit, who merged it and when: the server records every one "
        "and settles the ticket, so nothing asks to push or to record it by hand.",
        settled_by="started_tickets/drain.py:settle_merged",
        pinned_by="tests/teatree_started_tickets/test_persons_forge_merge_records_itself.py"
        "::TestAPersonsMergeOnTheForgeRecordsItselfAndTheTicketMovesOn",
    ),
    _server(
        "a ticket with no recorded work repository",
        "The ticket waits for a work repository. The sweep withdraws a start card already out for it.",
        settled_by="core/intake/ticket_start_approval.py:_has_no_repository",
        pinned_by="tests/teatree_core/intake/test_ticket_start_approval.py::TestTheStartCard"
        "::test_a_start_card_waits_for_a_work_repository",
    ),
    _server(
        "the start of the factory's own repair",
        "With the act switch on, a ticket the monitor filed for the factory's own fault and the row of an obligation "
        "its own loops raised start on the self-repair path with no card; with it off, only the loop-raised row is "
        "recorded with no card, and a monitor ticket with a recorded work repository raises its start card.",
        settled_by="core/intake/ticket_start_approval.py:start_own_repair",
        pinned_by="tests/teatree_core/intake/test_factory_repairs_raise_no_start_card.py"
        "::TestAnObligationTheFactorysLoopsRaisedIsItsOwnRepair",
    ),
    _server(
        "a release's critical workflow whose every loop is held on purpose",
        "A workflow whose every loop a preset, an override, a hold or FACTORY_DISABLED_LOOPS holds does not run. "
        "Its row records the hold as a warning and no broken-workflow card is raised for it.",
        settled_by="box_probe/critical_workflows.py:CriticalWorkflow.row",
        pinned_by="tests/teatree_box_probe/test_critical_workflows.py::TestTheVerifyStage",
    ),
    _server(
        "a stuck pull request whose checkout is gone",
        "The checkout no longer exists, so the next dispatch drain retires the obligation by itself.",
        settled_by="core/escalation/raise_card.py:SELF_RESOLVERS",
        pinned_by="tests/teatree_core/escalation/test_raise_card.py::SelfResolvesWithoutRecordingAnything",
    ),
    _owner(
        "agents/coordinator_capabilities.py:ask_about_danger",
        "danger.decision",
        "A run is about to tear down a checkout or discard work: irreversible loss is the owner's to allow.",
    ),
    _owner(
        "agents/reactive_envelope_recorders.py:<module>",
        _PUBLIC_POST,
        "A drafted reply could not go out in its own thread: what is said in the owner's name is their call.",
    ),
    _owner(
        "agents/reactive_envelope_recorders.py:_maybe_record_escalation_card",
        "decision",
        "A composed escalation whose self-resolver found no fact that settles it: keep trying or stop is judgment.",
    ),
    _owner(
        "box_probe/critical_workflows.py:_ask_the_admins",
        _ARCHITECTURE,
        "A release started with a broken critical workflow: carrying on or rolling back trades safety for delivery.",
    ),
    _owner(
        "core/answering/coordinator_actions.py:_request_work",
        _PRODUCT_SCOPE,
        "A colleague asked for work: whether the factory takes on someone else's work is product scope.",
    ),
    _owner(
        "core/answering/escalation.py:_unserved_card",
        "decision",
        "A running task's escalation the coordinator left unanswered keeps the decision kind the agent named.",
    ),
    _owner(
        "core/answering/news_candidate_card.py:record_decision",
        _PRODUCT_SCOPE,
        "The owner decides whether to keep a proposed change from a news article for future work.",
    ),
    _owner(
        "core/asking/standing_question.py:_card",
        _ARCHITECTURE,
        "Words become a standing rule of the factory only on the owner's always answer.",
    ),
    _owner(
        "core/factory/held_review_card.py:hold_card",
        _PRODUCT_SCOPE,
        "Reviewed tickets still hold unshipped changes: shipping them or coding again is a scope choice.",
    ),
    _owner(
        "core/factory/parked_ticket_decision.py:ask_owner_about_parked",
        _IRREVERSIBLE,
        "Long-parked tickets: retiring them drops their work for good.",
    ),
    _owner(
        "core/gates/directive_interpret_gate.py:<module>",
        _ARCHITECTURE,
        "The interpreter cannot read the owner's directive without their clarification.",
    ),
    _owner(
        "core/gates/gate_escape_request.py:request_owner_escape",
        "AdminDecision.CREDENTIALS",
        "One exception past a human-only gate loosens a guard rail, which needs the owner's recorded yes.",
    ),
    _owner(
        "core/gates/merge_item_waiver.py:request_merge_item_waiver",
        _ARCHITECTURE,
        "Accepting a merge critic's finding waives a check on what merges.",
    ),
    _owner(
        "core/issue_writes/held_description.py:hold_description",
        _PRODUCT_SCOPE,
        "Changing the text of admitted work changes what an admin said yes to.",
    ),
    _owner(
        "core/intake/ticket_start_approval.py:_card",
        _PRODUCT_SCOPE,
        "Which intaken issue the factory starts is product scope; the factory's own repairs never reach this card.",
    ),
    _owner(
        "core/management/commands/questions.py:record",
        "kind",
        "An agent's own card, refused unless it names one of the six owner decisions with the facts it checked.",
    ),
    _owner(
        "core/management/commands/recipe.py:<module>",
        _ARCHITECTURE,
        "A new scoring recipe changes how the factory judges work.",
    ),
    _owner(
        "core/merge/void_request.py:request_void",
        _IRREVERSIBLE,
        "Voiding a recorded merge rewrites the merge record.",
    ),
    _owner(
        "core/models/blocked_step.py:card",
        "_DECISION[self.cause]",
        "A step still blocked after its repairs: a requirement, a missing access, a repeating failure or a guard.",
    ),
    _owner(
        "core/models/task_handoff.py:record_deferred_question",
        AGENT_ENVELOPE_DECISION,
        "A headless agent stopped on a named owner decision; a stop a misfit row proves is none is settled first.",
    ),
    _owner(
        "core/review/mr_state_question.py:ask_owner_to_post",
        _PUBLIC_POST,
        "A review request is said to colleagues in the owner's name.",
    ),
    _owner(
        "core/review/owner_waits.py:_post_card",
        _PUBLIC_POST,
        "A live review comment is said to a colleague in the owner's name.",
    ),
    _owner(
        "core/worktree/survivor_notice.py:page_surviving_checkout",
        _IRREVERSIBLE,
        "Stopping writers still live in a checkout can lose their work.",
    ),
    _owner(
        "core/worktree/unshipped_work.py:escalate_unshipped_work_once",
        _IRREVERSIBLE,
        "A retired ticket still holds unshipped work: discarding it is irreversible.",
    ),
    _owner(
        "loop/own_mr_fix_rounds.py:_post_bound_card",
        _ARCHITECTURE,
        "An own merge request still red at its round bound: more rounds or smaller steps is an approach choice.",
    ),
    _owner(
        "loop/scanners/inert_gate_questions.py:<module>",
        _ARCHITECTURE,
        "Shipped checks are switched off with no recorded decision: switching a guard back on or not is the owner's.",
    ),
    _owner(
        "loop/scanners/override_lift.py:_proposal_for",
        _ARCHITECTURE,
        "Lifting a manual override the owner set changes what they ordered.",
    ),
    _owner(
        "loop/scanners/triage_cards.py:card_for",
        _PRODUCT_SCOPE,
        "Closing an issue that waits for triage is product scope.",
    ),
    _owner(
        "loops/dream/lesson_digest.py:_card",
        _ARCHITECTURE,
        "Turning dream lessons into work changes the factory's own rules.",
    ),
    _owner(
        "merge_critic/critic_refusals.py:_ask_once",
        "AdminDecision.MONEY_OR_PLAN",
        "Running a merge check its runs refused several times again spends past its budget.",
    ),
    _owner(
        "merge_critic/critic_rounds.py:ask_once",
        _ARCHITECTURE,
        "Waiving a check that failed every round loosens what merges.",
    ),
    _owner(
        "merge_gates/merge_ask.py:_why_card",
        _IRREVERSIBLE,
        "The owner held a merge: only they say what has to change first.",
    ),
    _owner(
        "merge_gates/merge_request_review_head.py:_hold_red",
        _IRREVERSIBLE,
        "A held review waits behind a red pipeline whose one fix attempt is spent.",
    ),
    _owner(
        "merge_gates/merge_request_review_head.py:_hold_unlanded",
        _IRREVERSIBLE,
        "An own merge request's worktree holds unlanded work: landing or dropping it can lose work.",
    ),
    _owner(
        "merge_gates/renovate_fix.py:_ask_at_the_bound",
        _ARCHITECTURE,
        "A Renovate merge request still fails at its round bound: more rounds or smaller steps.",
    ),
    _owner(
        "owner_asks/cards.py:_unquoted_card",
        _IRREVERSIBLE,
        "The owner's own ask: only they acknowledge a delivery, accept a reading, answer an input or keep an order.",
    ),
    _owner(
        "owner_asks/filing_cards.py:_card_for",
        _IRREVERSIBLE,
        "Filing the owner's message as a request needs their yes on how it was read.",
    ),
    _owner(
        "smoke/smoke_followup.py:_card",
        _ARCHITECTURE,
        "A stuck smoke run with no known blocker: which fix to apply is judgment.",
    ),
    _owner(
        "smoke/smoke_short_tier.py:_admin_question",
        _ARCHITECTURE,
        "The short smoke tier's own question, answered by the tier and rolled back before anyone is asked.",
    ),
    _owner(
        "started_tickets/asks.py:record_evidenced_ask",
        _ARCHITECTURE,
        "A started ticket stopped after its repairs: try again, investigate or drop it; a done ticket settles first.",
    ),
    _owner(
        "started_tickets/ci_definition.py:_ask",
        _ARCHITECTURE,
        "A branch changes the CI definition, which changes the checks that guard the repository.",
    ),
    _owner(
        "started_tickets/owed_merge_request.py:ask_over_refusal",
        _ARCHITECTURE,
        "The forge refused to open the merge request a branch owes: try again or find out why first.",
    ),
    _owner(
        "started_tickets/parks.py:_repairs_refused_card",
        _ARCHITECTURE,
        "The checks refused a push after three repairs, and the factory never pushes work its checks refuse.",
    ),
    _owner(
        "started_tickets/push_asks.py:record_gate_abort",
        _ARCHITECTURE,
        "Pushing past checks that never finished loosens a guard.",
    ),
    _owner(
        "ticket_intake/intake_refusal_notice.py:_card",
        "decision",
        "Intake refused an issue: registering a person, or choosing its loop or repository, is the owner's.",
    ),
    _owner(
        "ticket_intake/intake_start_gate.py:_record_card",
        _PRODUCT_SCOPE,
        "Which issue the factory starts is product scope.",
    ),
    _owner(
        "user_secrets/claude_relogin.py:_ask",
        "AdminDecision.CREDENTIALS",
        "A refused Claude login is signed in again only by its person, with the code the sign-in page shows.",
    ),
)


__all__ = ["AGENT_ENVELOPE_DECISION", "OWNER_CARD_KINDS", "CardClass", "OwnerCardKind"]

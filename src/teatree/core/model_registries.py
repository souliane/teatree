"""App-ready population of the model-callable registries.

The models are the lowest stratum of ``teatree.core``; gates, the overlay
resolvers, and the cost layer all depend ON the models. A model that imported
them directly would form an intra-``core`` up-edge (invisible to tach inside the
single ``core`` node). The edge is inverted through
``teatree.core.modelkit.gate_registry``: the higher modules register their
callables here, and the models fetch them by name at call time.

``CoreConfig.ready`` calls :func:`populate_model_registries` exactly where the
ordering matters — register gates → register resolvers → register cost — before
``register_signals`` runs. The registry dicts are idempotent (a re-registration
overwrites the same key), so a second ``ready()`` (test re-entry, in-process
``call_command``) is a no-op, not a duplicate-key error.
"""

from typing import TYPE_CHECKING

from teatree.core import overlay_loader
from teatree.core.admission.measured_runtime import recorded_loop_danger, recorded_measures
from teatree.core.admission_priority import admission_claim_order
from teatree.core.deterministic_phases import deterministic_phase_runner
from teatree.core.factory.phase_task_mint import mint_task, refuse_mint
from teatree.core.factory.task_relevance import irrelevance_reason, state_irrelevance_reason, superseded_reason
from teatree.core.factory.task_retirement import first_relevant_pk
from teatree.core.factory.task_retirement_signals import retire_open_tasks
from teatree.core.factory.yield_gate import start_brake_denial
from teatree.core.gates.e2e_repo_scope import has_mandatory_e2e_scope
from teatree.core.intake import ticket_wanted_park
from teatree.core.intake.default_branch_delivery import delivered_on_default_branch
from teatree.core.managers_admission import in_loop_lane, register_recorded_measures
from teatree.core.merge.e2e_request_diff import published_e2e_diff
from teatree.core.mode_resolution import colleague_review_held
from teatree.core.modelkit.gate_registry import MATCHING_CLONE, STANDING_ORDER, register_gate, register_resolver
from teatree.core.models.review_checkout import pull_request_owing_review, pull_request_to_review
from teatree.core.models.self_review import SelfReview
from teatree.core.models.self_review_blocks import read_fix_rounds
from teatree.core.models.shippable_work import shipping_checkout
from teatree.core.models.task_phase_disposition import PHASE_ACTING_STATES
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.overlay_loader import repo_project_paths_for_ticket
from teatree.core.overlays.repo_ownership import checkout_owner_overlay
from teatree.core.owner_grant_source import quote_in_record
from teatree.core.owner_grant_subjects import path_subjects
from teatree.core.review import pr_open_state as _pr_open_state
from teatree.core.review.live_head import live_head_at
from teatree.core.review.self_review_carry import self_review_answer_stands, self_review_carried
from teatree.core.review.self_review_note import publish_once_committed
from teatree.core.review.shipping_hold_notice import send_shipping_hold_notice
from teatree.core.worktree.clone_paths import dispatch_worktree_root, matching_clone
from teatree.core.worktree.path_lookup import can_materialize_checkout
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.core.worktree.worktree_paths import path_spellings
from teatree.loop.owner_identity import asker_level
from teatree.personal_actions import RiskyAction, can_act

if TYPE_CHECKING:
    from types import ModuleType

    from teatree.core.backend_protocols import PrOpenState
    from teatree.core.modelkit.question_card import QuestionCard
    from teatree.core.models.deferred_question import DeferredQuestion
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.ticket_review_admission import AdmissionFacts
    from teatree.core.models.worktree import Worktree
    from teatree.core.overlay import OverlayBase


def _dispatchable_for_claim(task: "Task") -> bool:
    if in_loop_lane(task.phase, task.pk) and (
        deterministic_phase_runner(task.phase) is not None or recorded_loop_danger()
    ):
        return False
    return task.ticket.has_dispatchable_overlay() and irrelevance_reason(task) is None and not start_brake_denial(task)


def _infer_overlay_for_url(url: str) -> str:
    # Re-read the module attribute at call time so a test patching
    # ``teatree.core.overlay_loader.infer_overlay_for_url`` is still seen by the
    # model that fetches this resolver from the registry.
    return overlay_loader.infer_overlay_for_url(url)


def _all_overlays() -> "dict[str, OverlayBase]":
    return overlay_loader.get_all_overlays()


def _carry_out_standing_order(row: "DeferredQuestion", card: "QuestionCard") -> bool:
    from teatree.core.answering.standing_order import carry_out_standing_order

    return carry_out_standing_order(row, card)


def _parts_ready_to_advance(task: "Task", ticket: "Ticket") -> bool:
    from teatree.core.task_parts.advance import ready_to_advance

    return ready_to_advance(task, ticket)


class _WorktreeAdoption:
    @staticmethod
    def _module() -> "ModuleType":
        from teatree.core.provision import worktree_adopt

        return worktree_adopt

    @classmethod
    def checkout_exit_identity(cls, ticket: "Ticket") -> tuple[object, ...]:
        return cls._module().checkout_exit_identity(ticket)

    @classmethod
    def adopt_named_checkouts(cls, ticket: "Ticket", *, preview: bool = False) -> "list[Worktree]":
        return cls._module().adopt_named_checkouts(ticket, preview=preview)


def _resolve_overlay_name(name: str) -> str | None:
    return overlay_loader.resolve_overlay_name(name)


def _running_checkout_overlay() -> str:
    hooks = [overlay.loop_ticket_overlay for overlay in overlay_loader.get_all_overlays().values()]
    loop_ticket_overlay = next((hook for hook in hooks if hook is not None), lambda: "")
    if overlay_name := loop_ticket_overlay():
        return overlay_name
    return checkout_owner_overlay() or ""


def _read_pr_open_state(ticket: "Ticket") -> "PrOpenState":
    return _pr_open_state.read_pr_open_state(ticket)


def _review_admission_facts(ticket: "Ticket") -> "AdmissionFacts":
    return _pr_open_state.read_admission_facts(ticket)


def _self_review_holds(ticket: "Ticket") -> bool:
    return SelfReview.open_hold_for(ticket) is not None


def _shipping_self_review_reads(ticket: "Ticket") -> None:
    SelfReview.owed_at_checkout(ticket, shipping_checkout(ticket), queue_review=False)


def _completion_acts_in(phase: str, state: str) -> bool:
    return state in PHASE_ACTING_STATES.get(phase, frozenset())


def _mandatory_e2e_review(ticket: "Ticket", *, at_merge: bool = False) -> "OverlayBase | None":
    open_merge = at_merge and ticket.pk is not None and has_open_merge_request(ticket)
    if not ticket.overlay and not open_merge:
        return None
    overlay = overlay_loader.get_overlay(ticket.overlay or None)
    if has_mandatory_e2e_scope(overlay):
        return overlay
    if open_merge and not can_act(RiskyAction.MERGE_WITHOUT_E2E):
        return overlay
    return None


def _apply_start_card_answer(row: "DeferredQuestion") -> bool:
    from teatree.core.intake import ticket_start_approval

    return ticket_start_approval.apply_answer(row)


def populate_model_registries() -> None:
    """Import every gate (self-registering) and register the resolvers + cost factories."""
    # Importing a gate module runs its module-level ``register_gate(...)`` call.
    from teatree.core.cost import register_cost_factories
    from teatree.core.gates import (  # noqa: F401 — deferred: call-time import, kept lazy; re-export
        critic_gate,
        design_critic_gate,
        dod_gate,
        e2e_mandatory_gate,
        fix_dod_gate,
        integration_review_gate,
        merge_evidence_gate,
        plan_currency_gate,
        plan_gate,
        review_context_gate,
        rubric_gate,
    )

    register_gate("self_review_hold", _self_review_holds)
    register_resolver("shipping_self_review_reads", _shipping_self_review_reads)
    register_resolver("pull_request_owing_review", pull_request_owing_review)
    register_resolver("pull_request_to_review", pull_request_to_review)
    register_resolver("completion_acts_in", _completion_acts_in)
    register_resolver("fix_round_reads", read_fix_rounds)
    register_resolver("all_overlays", _all_overlays)
    register_resolver(STANDING_ORDER, _carry_out_standing_order)
    register_resolver("infer_overlay_for_url", _infer_overlay_for_url)
    register_resolver("resolve_overlay_name", _resolve_overlay_name)
    register_resolver("running_checkout_overlay", _running_checkout_overlay)
    register_resolver(MATCHING_CLONE, matching_clone)
    register_resolver("pr_open_state", _read_pr_open_state)
    register_resolver("pr_live_head", live_head_at)
    register_resolver("review_admission_facts", _review_admission_facts)
    register_resolver("colleague_review_held", colleague_review_held)
    register_resolver("owner_stop_stands", _pr_open_state.stopped_by_the_owner)
    register_resolver("repo_project_paths", repo_project_paths_for_ticket)
    register_resolver("dispatch_worktree_root", dispatch_worktree_root)
    register_resolver("mandatory_e2e_review", _mandatory_e2e_review)
    register_resolver("published_e2e_diff", published_e2e_diff)
    register_resolver("shipping_hold_notice", send_shipping_hold_notice)
    register_resolver("irrelevance_reason", irrelevance_reason)
    register_resolver("state_irrelevance_reason", state_irrelevance_reason)
    register_resolver("current_default_delivery", delivered_on_default_branch)
    register_resolver("superseded_reason", superseded_reason)
    register_resolver("first_relevant_pk", first_relevant_pk)
    _register_task_resolvers()
    register_recorded_measures(recorded_measures)
    register_cost_factories()


def _register_task_resolvers() -> None:
    """What the task models ask of the modules above them."""
    register_resolver("admission_claim_order", admission_claim_order)
    register_resolver("deterministic_phase_runner", deterministic_phase_runner)
    register_resolver("dispatchable_for_claim", _dispatchable_for_claim)
    register_resolver("mint_task", mint_task)
    register_resolver("refuse_mint", refuse_mint)
    register_resolver("start_card_applier", _apply_start_card_answer)
    register_resolver("not_wanted_card_applier", ticket_wanted_park.apply_answer)
    register_resolver("retire_open_tasks", retire_open_tasks)
    register_resolver("publish_once_committed", publish_once_committed)
    register_resolver("self_review_carried", self_review_carried)
    register_resolver("self_review_answer_stands", self_review_answer_stands)
    register_resolver("quote_in_record", quote_in_record)
    register_resolver("path_subjects", path_subjects)
    register_resolver("asker_level", asker_level)
    register_resolver("path_spellings", path_spellings)
    register_resolver("target_branch", resolve_target_branch)
    register_resolver("can_materialize_checkout", can_materialize_checkout)
    register_resolver("checkout_exit_identity", _WorktreeAdoption.checkout_exit_identity)
    register_resolver("adopt_named_checkouts", _WorktreeAdoption.adopt_named_checkouts)
    register_resolver("parts_ready_to_advance", _parts_ready_to_advance)

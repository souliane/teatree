"""Static routing tables and action data types for the loop dispatcher.

The dispatcher (:mod:`teatree.loop.dispatch`) routes each ``ScanSignal`` to
an action by consulting these maps. Splitting the pure data out of the
dispatcher keeps the routing logic readable: the maps below are *what* each
signal kind routes to; the dispatcher is the *order* the maps are consulted.
"""

from dataclasses import dataclass, field
from typing import Any, Literal

from teatree.core.modelkit.phases import SUBAGENT_BY_PHASE

ActionKind = Literal["statusline", "agent", "webhook", "mechanical"]
type ActionPayload = dict[str, Any]


@dataclass(frozen=True, slots=True)
class DispatchAction:
    """One side-effect produced by the dispatcher for a tick."""

    kind: ActionKind
    zone: str  # statusline zone or agent name (depending on kind)
    detail: str
    payload: ActionPayload = field(default_factory=dict)


AGENT_BY_KIND: dict[str, str] = {
    "reviewer_pr.new_sha": "t3:reviewer",
    "reviewer_pr.unreviewed": "t3:reviewer",
    "reviewer_pr.approval_dismissed": "t3:reviewer",
    # The Claude self-PR review fallback runs as the SAME ``t3:reviewer``
    # sub-agent a colleague review uses. The ``ClaudeSelfPrReviewScanner`` payload
    # carries ``self_pr=True``, which routes ``persistence._handle_reviewer`` to its
    # self-PR branch (per-SHA ``SelfPrReviewClaim`` dedup + reviewing Task).
    "self_pr_review.dispatch": "t3:reviewer",
    # A failing MR/PR routes to the debug agent. Mirrored
    # into the statusline (via _DUAL_DISPATCH) so the user sees the red
    # MR even when the agent's dispatch is gated by the
    # ``RedMrFixAttempt`` ledger.
    "my_pr.failed": "t3:debug",
    # A merge request that no longer merges cleanly routes to the same fix agent
    # as a red one: both are the branch being un-mergeable, and the remedy is a
    # worktree change (merge the target branch in — never a rebase). The payload's
    # ``fix_kind`` is what separates the two remedies and their ledger slots.
    # ``my_pr.conflict_unknown`` deliberately has NO route here: an unread merge
    # state is not evidence of a conflict, so it surfaces and dispatches nothing.
    "my_pr.conflicted": "t3:debug",
    # Our own merge request whose title or first line fails its repository's check and the factory could not
    # rewrite: the same fix agent rewrites the text (``fix_kind`` ``text_check``), never a card.
    "my_pr.text_refused": "t3:debug",
    # The owner's fix-vs-post rule, made legible in the routing table itself: a
    # review finding on an MR OUR OWN identity (or our declared bot) authored routes
    # to the same fix agent as CI-redness, because a comment on our own MR merely
    # registers a defect against ourselves. The sibling kind ``my_pr.draft_notes`` —
    # a colleague's MR, or an author we could not resolve — has NO route here and
    # only surfaces, so a branch is never written to on an unresolved identity. The
    # scanner (:mod:`teatree.loop.scanners.pr_findings`) owns the decision; nothing
    # downstream re-derives it.
    "my_pr.findings_to_fix": "t3:debug",
    # A Slack reaction/mention on an MR-bearing message routes to the
    # reviewer pipeline. The maker/checker boundary (BLUEPRINT §17.8) is
    # preserved because the reviewer agent runs as a separate dispatch from
    # whatever produced the Slack message.
    "slack.review_intent": "t3:reviewer",
    # A user RED CARD signal routes to the orchestrator, whose
    # corrective-action workflow identifies the upstream teatree gap and
    # files the enforcement issue. The signal payload carries the
    # ``RedCardSignal`` row id so the orchestrator can stamp the filed
    # issue URL back onto the row via ``RedCardSignal.link_issue``.
    "red_card.signal": "t3:orchestrator",
    # A newly-admitted issue routes to the orchestrator as a MAKER-side
    # kickoff — it starts the normal maker pipeline. It issues no MergeClear and
    # gains no new merge authority (the §17.4 maker≠checker boundary is
    # untouched). Mirrored into the statusline below so the user sees the
    # admitted issue without waiting on the agent.
    "issue_intake.admitted": "t3:orchestrator",
}

STATUSLINE_ZONE_BY_KIND: dict[str, str] = {
    "checkout_park.rearmed": "in_flight",
    "dead_worktree_rows.released": "in_flight",
    "task.premise_changed": "in_flight",
    "architectural_review.queued": "in_flight",
    "architectural_review.held": "action_needed",
    "docs_refresh.queued": "in_flight",
    "docs_refresh.held": "action_needed",
    "evals.queued": "in_flight",
    "evals.held": "in_flight",
    "evals.parked": "action_needed",
    "merge.unaudited": "action_needed",
    "owner_action.result": "in_flight",
    "review_nag.mention_held": "action_needed",
    # The MR-triage surveyor names what an open MR needs next. Every verdict it
    # emits is an owner decision it deliberately does not take, so it belongs where
    # the owner looks for what they owe rather than in the in-flight fallback.
    "mr_triage.verdict": "action_needed",
    "my_pr.failed": "action_needed",
    "my_pr.draft_notes": "action_needed",
    "my_pr.manual_action": "action_needed",
    "my_pr.findings_to_fix": "action_needed",
    "my_pr.open": "in_flight",
    # Both halves of the conflict sweep are owed work the operator must see. The
    # confirmed conflict is mirrored alongside its agent dispatch (see DUAL_DISPATCH);
    # the unreadable merge state has no agent at all, so this row IS its whole
    # visibility — without it an unanswerable probe would be indistinguishable from a
    # clean merge request.
    "my_pr.conflicted": "action_needed",
    "my_pr.conflict_unknown": "action_needed",
    "slack.mention": "action_needed",
    "slack.dm": "action_needed",
    "slack.review_intent": "action_needed",
    "slack.broadcast_unreadable_links": "action_needed",
    "red_card.signal": "action_needed",
    # An admitted issue is in-flight maker work the user should see
    # surfaced while the orchestrator picks it up.
    "issue_intake.admitted": "action_needed",
    # Board janitor. Emitted ONLY per APPLIED transition (a run that changed
    # nothing is silent), so it is the record of cards teatree moved on its own — a
    # completed action, not a request, hence in_flight rather than action_needed.
    "board.reconciled": "in_flight",
    # A standing manual override whose reason reads as resolved: a QUESTION for the owner,
    # never an action teatree takes — proposing is not lifting.
    "override.lift_candidate": "action_needed",
    # A shipped gate that has never fired and nobody decided to leave off.
    "gate.undecided": "action_needed",
    # Control-DB leftovers the owner could reclaim — a proposal, never a deletion.
    "disk.reclaimable": "action_needed",
    "ticket.active": "anchors",
    "ticket.disposition_candidate": "action_needed",
    "ticket.stale": "action_needed",
    # Reviewer-assigned PRs also dispatch to the t3:reviewer agent below,
    # but we mirror them into the statusline so the user sees what's
    # pending review without waiting on the agent to act.
    "reviewer_pr.new_sha": "action_needed",
    "reviewer_pr.unreviewed": "action_needed",
    "reviewer_pr.approval_dismissed": "action_needed",
    # Inbound webhook events. `recorded` is the passive status-update
    # case — relegated to in_flight so a noisy CI doesn't flood action_needed.
    "incoming_event.alert": "action_needed",
    "incoming_event.task_needed": "action_needed",
    "incoming_event.merge_needed": "action_needed",
    "incoming_event.merge_blocked": "action_needed",
    "incoming_event.merge_escalation": "action_needed",
    "incoming_event.recorded": "in_flight",
    # A captured inbound DIRECTIVE surfaces for the operator — a new
    # self-modification directive awaits interpretation + human ratification.
    "incoming_event.directive_captured": "action_needed",
    # Resource-pressure scanner — WARN-band advisories and any
    # cleanup failure surface in action_needed; the freeing itself routes
    # through the mechanical handler below. ``ram_kill_candidate`` is
    # statusline-only (never an agent) so a flagged process-kill remains a
    # user-visible advisory, not an autonomous action.
    "resource.pressure_warn": "action_needed",
    "resource.cleanup_failed": "action_needed",
    "resource.ram_kill_candidate": "action_needed",
    # The RAM half of the ladder ran dead on Linux for as long as it existed,
    # because a probe that could not answer returned nothing and a box with no guard
    # rendered exactly like a healthy one. An inert probe is the operator's problem to
    # fix, not background noise, so it sits in action_needed next to real pressure.
    "resource.probe_inert": "action_needed",
    "resource.reclaim_blocked": "action_needed",
    # A probe that answered about the CONTAINER rootfs instead of the host volume is
    # confidently wrong rather than absent — same operator remedy, so the same zone.
    "resource.probe_degraded": "action_needed",
    # Task-sweep — an orphaned (unverifiable) teatree task surfaces for
    # operator review; the completion path routes through the mechanical handler below.
    "task.orphaned": "action_needed",
    # Directive 32's weekly skim: the question it records asks the owner which memories
    # to promote and which to drop, so the signal IS a pending owner decision — the
    # generic in_flight fallback would file it under work-in-progress instead.
    "memory.skim_promotable": "action_needed",
    # A per-question bump follows an unanswered first post and remains an owner action.
    "deferred_question.resurfaced": "action_needed",
    # Operator config gap, not per-MR bookkeeping — exempted from the drop below.
    "review_request_merge_react.missing_scope": "action_needed",
    # A resumed review request. The reply tells colleagues a held merge request is reviewable
    # again, so the owner sees what went out under their name. The other three
    # are the reasons a resume did NOT go out: an unreadable pause and a blocked
    # post each need the operator (a Slack scope, a recorded approval) or the
    # request stays held with nothing on the channel saying so; a transport
    # failure released its claim and retries, so it is in-flight rather than owed.
    "review_request.resumed": "action_needed",
    "review_request.pause_unreadable": "action_needed",
    "review_request.authorship_unreadable": "action_needed",
    "review_request_merge_react.authorship_unreadable": "action_needed",
    "review_request.resume_gated": "action_needed",
    "review_request.resume_mention_held": "action_needed",
    "review_request.resume_failed": "in_flight",
    # The review-channel rule held a post (a message already today, a reminder not yet due): routine.
    "review_channel.held": "in_flight",
    # The followup sender: a sent request went out under the owner's name and a refusal is put
    # to them; a deferral (a hold, a declined or moved head, a transient read) retries itself.
    "review_request.sent": "action_needed",
    "review_request.send_refused": "action_needed",
    "review_request.send_deferred": "in_flight",
    # pr_sweep flag-level signals the scanner refuses to act on autonomously
    # (see is_pr_sweep_flag): a conflicted open PR, a green
    # solo-overlay PR with no recorded independent cold-review, a PR whose
    # required red judged a stale base that the sweep declined to merge-update
    # itself (over the per-tick cap, already attempted at this head, or
    # not the operator's own PR), and a colleague-facing own PR that is
    # green+clean+up-to-date but uncleared — mergeable, awaiting the operator's
    # review-request decision. All need an operator decision, so they surface in
    # action_needed rather than being dropped with the rest of the diagnostic
    # pr_sweep.* family. An APPLIED merge-update (``pr_sweep.branch_updated``) is
    # a completed action, not a request, so it stays in the diagnostic family.
    "pr_sweep.flag_conflict": "action_needed",
    "pr_sweep.flag_no_review": "action_needed",
    "pr_sweep.flag_held": "action_needed",
    "pr_sweep.needs_branch_update": "action_needed",
    "pr_sweep.flag_mergeable": "action_needed",
    # A persistent refusal — every reason that rides ``decision="blocked"``,
    # ``keystone_refused`` among them — is the same shape: the sweep declined and
    # will decline again next pass, so it needs an operator decision rather than
    # another silent log line.
    "pr_sweep.blocked": "action_needed",
    "pr_sweep.waiting_on_critic": "in_flight",
    # Owner-DM hygiene sweep. Emitted ONLY when the pass actually resolved
    # something (a pass with nothing to do is silent), so it is the record of
    # threads teatree closed on the owner's behalf — they must see that it
    # happened rather than find questions silently gone. It reports a COMPLETED
    # action, never a request, so it renders in ``in_flight`` rather than
    # crowding ``action_needed``.
    "dm_sweep.resolved": "in_flight",
}

# Diagnostic signal kinds that intentionally do NOT render to the statusline.
# ``outbound.audit_skipped`` is emitted once per unverifiable claim per tick —
# without this drop, N unverifiable claims fill the in_flight zone with N
# identical rows ("No verifier for <kind> overlay=<overlay>") and crowd out
# real signal. The signal is still emitted so internal counts work;
# only the statusline rendering is suppressed.
STATUSLINE_DROP_KINDS: frozenset[str] = frozenset(
    {
        "outbound.audit_skipped",
        "triage_assessor.queued",
        "triage_assessor.held",
        "architectural_review.not_due",
        "docs_refresh.not_due",
        "evals.not_due",
        "triage_assessor.not_due",
    }
)

# Signal-kind *prefixes* of pure scanner bookkeeping, kept off the statusline.
STATUSLINE_DROP_PREFIXES: tuple[str, ...] = (
    "pull_main_clone.",
    "pr_sweep.",
    "outbound.",
    "review_nag.",
    "review_request_merge_react.",
    # The review-DONE ack is the same shape as its merge-react sibling: the
    # reaction IS the user-visible outcome, posted on the colleague's broadcast.
    # Re-rendering it as a statusline row would duplicate a signal the user
    # already sees in Slack, once per tick until the window closes.
    "review_done_ack.",
    "dogfood_smoke.",
    "scanning_news.",
    "backlog_sweep.",
)

# pr_sweep flag-level kinds the scanner deliberately did NOT act on: a merge
# conflict, a missing independent cold-review on a solo overlay, a PR whose
# required red judged a stale base the sweep declined to merge-update,
# or a colleague-facing own PR that is mergeable but uncleared and
# awaits the operator's review-request decision, or a merge the keystone REFUSED
# (every ``decision="blocked"`` reason). They share the ``pr_sweep.``
# prefix for log grouping but must escape the diagnostic drop so the operator
# sees them.
PR_SWEEP_FLAG_KINDS: frozenset[str] = frozenset(
    {
        "pr_sweep.blocked",
        "pr_sweep.flag_conflict",
        "pr_sweep.flag_no_review",
        "pr_sweep.flag_held",
        "pr_sweep.needs_branch_update",
        "pr_sweep.flag_mergeable",
    }
)

# Reviewer signals dispatch to the agent AND mirror into the statusline so
# the user sees the pending review before the agent acts.
DUAL_DISPATCH: frozenset[str] = frozenset(
    {
        "reviewer_pr.new_sha",
        "reviewer_pr.unreviewed",
        "reviewer_pr.approval_dismissed",
        # The reviewer agent runs AND we mirror into the statusline so
        # the user sees the pending review-intent on a colleague's MR.
        "slack.review_intent",
        # The orchestrator runs AND we mirror the RED CARD into the
        # statusline so the user sees the pending corrective-action workflow.
        "red_card.signal",
        # The orchestrator runs (maker-side kickoff) AND we mirror the
        # admitted issue into the statusline so the user sees the in-flight work.
        "issue_intake.admitted",
        # The t3:debug agent runs AND we mirror the failed
        # PR into the statusline so the user sees the red MR even when
        # the ledger idempotency gate suppresses the agent dispatch on
        # a re-tick of the same head_sha.
        "my_pr.failed",
        # Same shape for a conflicted MR: the fix dispatches once per head, but
        # the conflict stays on the statusline every tick until it is resolved.
        "my_pr.conflicted",
        # And for an own MR carrying unimplemented review findings: the fix agent
        # runs once per head while the finding stays visible every tick until the
        # push clears it.
        "my_pr.findings_to_fix",
    },
)

# Signal kind → (DispatchAction kind, zone) when the side-effect is a
# fire-and-forget mechanical handler or webhook rather than an agent.
MECHANICAL_BY_KIND: dict[str, tuple[ActionKind, str]] = {
    "ticket.completion_detected": ("mechanical", "ticket_completion"),
    "ticket.reopen_needed": ("mechanical", "ticket_reopen"),
    # A reviewer-role ticket's PENDING reviewing task
    # is owed no review once ``get_pr_open_state`` confirms the PR MERGED or
    # CLOSED, or the ticket is settled in a state that admits no review —
    # never on mere absence from the reviewer-assignment scan. The
    # handler closes PENDING tasks only; a CLAIMED run belongs to the claim sweeps.
    "reviewer_pr.task_orphaned": ("mechanical", "reviewer_task_orphaned"),
    # ``list_review_requested_prs`` can surface an MR the user
    # authored (under any of their configured identities). Own MRs must
    # never dispatch ``t3:reviewer`` — they route to coder/debugger + a
    # colleague review-request. The scanner emits this signal when a
    # reviewing task already exists for a self-authored MR so the
    # mechanical handler completes it and the queue self-heals on the next
    # tick (the orphan sweep only reaps MERGED/CLOSED PRs, not open
    # self-authored ones).
    "reviewer_pr.task_self_authored": ("mechanical", "reviewer_task_self_authored"),
    "notion.unrouted": ("webhook", "n8n"),
    # Ac-reviewing-codebase auto-fix sweep emits this per
    # new finding → routes to ``t3:coder`` for the drift fix.
    "skill_drift_detected": ("agent", "t3:coder"),
    # Resource-pressure CRITICAL → mechanical freeing pass (allow-list
    # cache purge / idle-container stop; flag-gated worktree GC + SIGTERM).
    "resource.cleanup_needed": ("mechanical", "free_resources"),
    # Dormant-artifact sweep — its OWN job, deliberately NOT on the disk-CRIT
    # band: the reclaim loses nothing, so pressure-gating it only delayed it.
    "resource.artifacts_reclaimable": ("mechanical", "sweep_artifacts"),
    # Task-sweep — a teatree task whose artifact is terminal → the mechanical
    # handler RE-checks then completes it (never bulk, never on a stale read).
    "task.completion_detected": ("mechanical", "task_completion"),
    # Issue-disposition triage — a high-confidence DEAD issue
    # (already-shipped / exact-duplicate / obsolete) → the mechanical handler
    # closes it idempotently with an audit-trail comment. Never an agent: the
    # scanner can CLOSE noise but is physically unable to enqueue work.
    "issue_disposition.close_candidate": ("mechanical", "close_dead_issue"),
    # An answered triage card -> the mechanical applier closes, labels or leaves the issue.
    "triage_assessor.answered": ("mechanical", "apply_triage_answer"),
    #  snapshot warmer — a stale reference-DB snapshot →
    # mechanical restore+migrate+snapshot refresh, out-of-band from any
    # ticket-critical-path provision.
    "snapshot_warmer.refresh_needed": ("mechanical", "refresh_snapshot"),
    "db_backup.due": ("mechanical", "run_db_backup"),
    # The scanner flags stale ratchet pins on the core clone; the executor
    # only reports them. Never an agent — nothing here writes a fix.
    "ratchet.stale_pins": ("mechanical", "report_ratchet_staleness"),
}


def _mechanical_agent_zones() -> frozenset[str]:
    """The agent zones the mechanical table routes to (e.g. ``t3:e2e``, ``t3:coder``).

    A handful of ``MECHANICAL_BY_KIND`` rows are ``("agent", <zone>)`` — a
    scanner that mechanically classifies work but hands the *fix* to a phase
    agent (failed-E2E → ``t3:e2e``, skill-drift → ``t3:coder``). They are agent
    producers exactly like ``AGENT_BY_KIND``, so :data:`AGENT_ZONES` folds them
    in structurally rather than re-listing the zones.
    """
    return frozenset(zone for kind, zone in MECHANICAL_BY_KIND.values() if kind == "agent")


#: Every agent-dispatch *zone* a ``dispatch_*`` path can emit, derived
#: structurally from its three producers so a new producer widens this set
#: automatically: the ``AGENT_BY_KIND`` routes, the ``("agent", zone)`` rows of
#: ``MECHANICAL_BY_KIND``, and every ``SUBAGENT_BY_PHASE`` value (the per-phase
#: ``pending_task``/answering targets). This is the PRODUCER side of the
#: persistence executor contract: ``tests/conformance/test_registry_parity.py``
#: asserts every zone here is either a ``persistence._ZONE_HANDLERS`` consumer or
#: a ``PERSISTED_AT_SOURCE_ZONES`` no-op, so a new producer with no consumer
#: fails CI instead of silently dropping the dispatch.
AGENT_ZONES: frozenset[str] = (
    frozenset(AGENT_BY_KIND.values()) | _mechanical_agent_zones() | frozenset(SUBAGENT_BY_PHASE.values())
)

#: Zones that are persisted *by construction* — the ``pending_task`` re-emission
#: of rows that already exist as ``Task``s. ``dispatch_pending_task`` resolves a
#: pending row's ``(role, phase)`` to its agent via ``SUBAGENT_BY_PHASE``, so
#: every such value is a re-emission whose Task is already in the DB. Persisting
#: it again is a deliberate no-op (keyed off the carried ``task_id``), never a
#: silent fallthrough — the parity test proves ``AGENT_ZONES`` is exactly the
#: union of the handler consumers and this set.
PERSISTED_AT_SOURCE_ZONES: frozenset[str] = frozenset(SUBAGENT_BY_PHASE.values())

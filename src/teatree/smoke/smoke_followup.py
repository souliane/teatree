"""Follow a smoke run: raise one card when it is stuck, and once it has merged score it and open the fix tickets.

A stuck run still reports its failure when the admin cannot file in the destination. The follow-up asks again once
there is an action the admin can take. After the merge it reads the merge request, its head pipeline and
the issue from the forge into the rows the run leaves to it, closes an issue the merge left open through the one
close verb (only an issue carrying the smoke label), reads the rubric on the default branch, and opens one fix ticket
per entry that failed or was blocked, so the admins are asked; an all-green run leaves one line. The worker also runs
each connector's probes once, so the integration rows come from its own run.
"""

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from teatree.config.loader import clone_root
from teatree.core.asking.ladder import ask
from teatree.core.backend_protocols import CodeHostBackend, IssueClose, IssueCloseReason, rollup_query_failed
from teatree.core.fleet.wire import claim_fault_fingerprint
from teatree.core.gates.closed_issue_dispatch_gate import IssueOpenState, open_state_from_payload
from teatree.core.intake.forge_payload import body_of, web_url_of
from teatree.core.intake.label_admission import payload_labels
from teatree.core.issue_hygiene import IssueWriteConflictError, close_with_rationale
from teatree.core.merge.github_checks import github_checks_verdict, github_failing_checks
from teatree.core.merge.gitlab_pipeline import classify_gitlab_pipeline
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.plain_sentence import one_sentence
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.blocked_work import CHASE_AFTER
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.newest_task import newest_of
from teatree.core.models.owner_card_subject import issue_subject
from teatree.core.notify import notify_user
from teatree.core.notify_types import NotifyKind
from teatree.core.review.code_review_wording import CODE_REVIEW, LEGACY_SMOKE_CHECK_ID, SMOKE_CHECK_ID
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.loop.scanners.base import ScanSignal, recent_iso_stamp
from teatree.ops.models.intake_refusal_notice import IntakeRefusalNotice
from teatree.seam_default.repos import declared_repos
from teatree.smoke import smoke_rubric
from teatree.smoke.connector_probes import CONNECTORS, WORKER_CHECKS, ProbeResult, RunContext, WorkerProbe
from teatree.smoke.smoke_blockers import KnownBlocker, match
from teatree.smoke.smoke_fix_ticket import file_fix_ticket
from teatree.smoke.smoke_scorecard import OUTCOME_KEY, outcome_of, score_runs
from teatree.smoke.smoke_stuck_ticket import can_file_stuck_ticket, file_stuck_ticket
from teatree.smoke.smoke_ticket import CHECKS, SMOKE_LABEL, TARGET_IDS, Places, open_runs, run_of
from teatree.smoke.worker_probes import SMOKE_RUN_KEY, smoke_runs
from teatree.types import RawAPIDict
from teatree.utils import git
from teatree.utils.command_redaction import scrub
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

CARD_PREFIX = "factory-smoke:"
EVIDENCE_KEY = "smoke_stuck"
#: The evidence key an applier stamps while it acts on an admin's answer, and how long that stamp holds others off.
APPLY_CLAIM_KEY = "smoke_applying"
APPLY_CLAIM_EXPIRES = dt.timedelta(minutes=15)
FIX_TICKET_LABEL, NOT_NOW = "File a factory fix ticket", "Not now"
APPLY, FIX_TICKET = "apply the fix", FIX_TICKET_LABEL.casefold()
_CLAIM_CAUSE = "Cause: "
#: A run whose tasks all sat still this long is stuck, as a failed one is.
STALL_AFTER = dt.timedelta(hours=2)


def default_rubric() -> str:
    """The rubric as it is on the default branch of the factory repo's clone, or ``""`` when it cannot be read."""
    clone = find_clone_path(clone_root(), repo) if (repo := declared_repos().factory_repo) else None
    if clone is None:
        return ""
    try:
        git.fetch(str(clone))
        if default := default_branch_or_empty(str(clone)):
            return git.run_strict(repo=str(clone), args=["show", f"origin/{default}:{smoke_rubric.PATH}"])
    except Exception:  # a clone that cannot fetch or has no rubric yet reads as no rubric
        logger.warning("the smoke rubric could not be read from %s", clone, exc_info=True)
        return ""
    logger.warning("the smoke rubric could not be read from %s: its default branch cannot be read", clone)
    return ""


def _options(blocker: KnownBlocker | None, stuck: dict[str, str]) -> tuple[CardOption, ...]:
    not_now = CardOption(NOT_NOW, "I leave the run as it is and ask you again in a day.")
    if blocker is not None and blocker.apply is not None:
        first = CardOption("Apply the fix", f"The factory tries again: {blocker.fix} The smoke run then goes on.")
    elif not can_file_stuck_ticket(stuck):
        return ()
    else:
        first = CardOption(FIX_TICKET_LABEL, "The factory files a fix ticket in its own repository.")
    return (replace(first, recommended=True), not_now)


def _ask_again_due(newest: DeferredQuestion) -> bool:
    """The newest card was answered "Not now", or dismissed, a day ago: the stuck run is put to the admin again."""
    if newest.answered_at is not None:
        return option_label(newest.answer_text).casefold() == NOT_NOW.casefold() and (
            timezone.now() - newest.answered_at >= CHASE_AFTER
        )
    return newest.dismissed_at is not None and timezone.now() - newest.dismissed_at >= CHASE_AFTER


def _last_progress(ticket: Ticket) -> dt.datetime | None:
    newest = newest_of(ticket.tasks.all())
    beat = ticket.tasks.aggregate(beat=Max("heartbeat_at"))["beat"]
    attempts = TaskAttempt.objects.filter(task__ticket=ticket).aggregate(
        started=Max("started_at"), ended=Max("ended_at")
    )
    created = newest.created_at if newest is not None else None
    moments = [moment for moment in (created, beat, *attempts.values()) if moment is not None]
    return max(moments, default=None)


def _card(run: str, url: str, title: str, error: str) -> bool:
    base = f"{CARD_PREFIX}{run}"
    asked = list(DeferredQuestion.objects.filter(Q(dedupe_marker=base) | Q(dedupe_marker__startswith=f"{base}:")))
    if asked and not _ask_again_due(max(asked, key=lambda row: row.pk)):
        return False
    marker = f"{base}:{len(asked) + 1}" if asked else base
    error = scrub(error)
    blocker = match(error)
    if blocker is not None and blocker.apply is not None and blocker.apply(error):
        return False
    stuck = {"run": run, "url": url, "error": error}
    if not (options := _options(blocker, stuck)):
        return False
    cause = blocker.cause if blocker else "The cause is not one the factory knows."
    question = "The smoke test is stuck: what should the factory do?"
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=(one_sentence(cause),),
        blocker="The factory could not settle it by itself.",
        why="The run proves the connectors, and it cannot go on while this stays unfixed.",
        options=options,
        if_unanswered="The run stays as it is, and I bump this card until you answer.",
        about=issue_subject(url, title),
    ).with_quote(question, error)
    with transaction.atomic():
        row = ask(question, card=card, marker=marker).row
        row.evidence |= {EVIDENCE_KEY: stuck}
        row.save(update_fields=["evidence"])
    return True


def apply_answer_row(row: DeferredQuestion) -> bool:
    """Act on an admin's answer to a stuck smoke run once; ``False`` when it is no admin answer, applied or held.

    The answer is claimed, acted on with no row lock held, then stamped applied, or released for the next tick when
    nothing was done. A claim older than :data:`APPLY_CLAIM_EXPIRES` is an applier that died, and is taken again.
    """
    if not row.answered_by_an_admin or (claimed := _claim(row.pk)) is None:
        return False
    answer, stuck = claimed
    applied = False
    try:
        applied = _act_on(answer, stuck)
    finally:
        _settle(row.pk, applied=applied)
    return applied


def _claim(pk: int) -> tuple[str, dict[str, str]] | None:
    now = timezone.now()
    with transaction.atomic():
        locked = DeferredQuestion.objects.select_for_update().get(pk=pk)
        stuck = locked.evidence.get(EVIDENCE_KEY)
        held = recent_iso_stamp(locked.evidence.get(APPLY_CLAIM_KEY), now=now, window=APPLY_CLAIM_EXPIRES)
        if locked.applied_at is not None or not stuck or held:
            return None
        locked.evidence[APPLY_CLAIM_KEY] = now.isoformat()
        locked.save(update_fields=["evidence"])
    return option_label(locked.answer_text).casefold().rstrip(".!"), stuck


def _act_on(answer: str, stuck: dict[str, str]) -> bool:
    if answer == APPLY and (blocker := match(stuck["error"])) is not None and blocker.apply is not None:
        return blocker.apply(stuck["error"])
    if answer == FIX_TICKET:
        return file_stuck_ticket(stuck)
    return answer == NOT_NOW.casefold()


def _settle(pk: int, *, applied: bool) -> None:
    with transaction.atomic():
        locked = DeferredQuestion.objects.select_for_update().get(pk=pk)
        locked.evidence.pop(APPLY_CLAIM_KEY, None)
        locked.applied_at = timezone.now() if applied else None
        locked.save(update_fields=["evidence", "applied_at"])


def _self_review_came_first(ticket: Ticket) -> bool:
    edges = ticket.transitions.state_edges()

    def first(state: str) -> object:
        return edges.filter(to_state=state).order_by("created_at").values_list("created_at", flat=True).first()

    reviewed, opened = first(Ticket.State.SELF_REVIEWED), first(Ticket.State.PR_OPENED)
    return reviewed is not None and (opened is None or reviewed <= opened)


def _with_the_self_review_checked(ticket: Ticket, rubric: smoke_rubric.Rubric) -> smoke_rubric.Rubric:
    """The rubric with its review entry as the ticket's own history says: worked when the review came first."""
    rubric = smoke_rubric.Rubric(
        rubric.header,
        tuple(
            replace(entry, id=SMOKE_CHECK_ID) if entry.id == LEGACY_SMOKE_CHECK_ID else entry
            for entry in rubric.entries
        ),
    )
    held = _self_review_came_first(ticket)
    return rubric.with_entries(
        smoke_rubric.Entry(
            SMOKE_CHECK_ID,
            "review",
            f"The {CODE_REVIEW} ran and recorded its verdict before the merge request opened.",
            smoke_rubric.WORKED if held else smoke_rubric.FAILED,
            f"the ticket's history shows {'the' if held else 'no'} {CODE_REVIEW} before the merge request opened",
            "" if held else f"Run the {CODE_REVIEW} before the merge request is opened.",
        ),
    )


_OPENED_TESTED = f"The merge request of this issue is opened, ready and not draft, after the {CODE_REVIEW}."
_CI_TESTED = "The head pipeline of the merge request is read from the forge; no job starts."
_MERGE_TESTED = "The merge request of this issue is merged through the normal merge path."
_CLOSED_TESTED = "This issue is closed after the merge, by the merge or by the follow-up's close."
_READ_FIX = "Check the factory's read access to the forge."
_STOPPED_FIX = "Read the worker log for this check: its probe stopped before it answered."
_CAPABILITY = {check.id: check.capability for check in CHECKS}


def _entry(check_id: str, tested: str, result: str, evidence: str, fix: str = "") -> smoke_rubric.Entry:
    return smoke_rubric.Entry(check_id, _CAPABILITY[check_id], tested, result, evidence, fix)


def _merge_request_unread(evidence: str) -> tuple[smoke_rubric.Entry, smoke_rubric.Entry]:
    return (
        _entry("gitlab-merge-request", _OPENED_TESTED, smoke_rubric.BLOCKED, evidence, _READ_FIX),
        _entry("merge", _MERGE_TESTED, smoke_rubric.BLOCKED, evidence, _READ_FIX),
    )


def _merge_request_entries(
    host: CodeHostBackend, url: str, ref: PrRef
) -> tuple[smoke_rubric.Entry, smoke_rubric.Entry]:
    """The ``gitlab-merge-request`` and ``merge`` entries from one read of the merge request on the forge."""
    try:
        state = host.fetch_pr_merge_state(slug=ref.slug, pr_id=ref.pr_id)
    except Exception as exc:
        logger.warning("smoke: the merge request %s could not be read", url, exc_info=True)
        return _merge_request_unread(f"the forge could not be read: {type(exc).__name__}")
    if not state.state:
        return _merge_request_unread("the forge did not say what state the merge request is in")
    opened = _entry("gitlab-merge-request", _OPENED_TESTED, smoke_rubric.WORKED, f"{url}, {state.state.lower()}")
    if state.is_merged:
        return opened, _entry(
            "merge", _MERGE_TESTED, smoke_rubric.WORKED, f"merged, commit {state.merge_commit_oid[:12]}"
        )
    evidence = f"the forge says the merge request is {state.state.lower()}"
    fix = "Approve its head under an admin's account and merge it through the normal merge path."
    return opened, _entry("merge", _MERGE_TESTED, smoke_rubric.FAILED, evidence, fix)


def ci_entry(host: CodeHostBackend, ref: PrRef) -> smoke_rubric.Entry:
    """The ``ci`` entry from the forge's checks at the head of the merge request: their state and where to read them."""
    try:
        head = LiveHeadRead.of(host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id))
        rollup = host.fetch_required_checks_rollup(slug=ref.slug, pr_id=ref.pr_id)
    except Exception as exc:
        logger.warning("smoke: the pipelines of %s could not be read", ref.slug, exc_info=True)
        evidence = f"the forge could not be read: {type(exc).__name__}"
        return _entry("ci", _CI_TESTED, smoke_rubric.BLOCKED, evidence, _READ_FIX)
    if head.unreadable or rollup_query_failed(rollup):
        evidence = "the forge could not name the head or list the pipelines of the merge request"
        return _entry("ci", _CI_TESTED, smoke_rubric.BLOCKED, evidence, _READ_FIX)
    judged = _github_ci_entry if ref.host_kind == "github" else _gitlab_ci_entry
    return judged(list(rollup), head.sha, ref)


def _gitlab_ci_entry(rollup: list[RawAPIDict], head: str, ref: PrRef) -> smoke_rubric.Entry:
    pipeline = select_head_pipeline(rollup, head, slug=ref.slug, pr_id=ref.pr_id)
    if pipeline is None:
        return _entry("ci", _CI_TESTED, smoke_rubric.NOT_TESTABLE, f"no pipeline ran at {head[:12]}")
    status = str(pipeline.get("status") or "")
    evidence = f"head pipeline {status}: {pipeline.get('web_url') or 'no link'}"
    match classify_gitlab_pipeline(status):
        case "green":
            return _entry("ci", _CI_TESTED, smoke_rubric.WORKED, evidence)
        case "failed":
            fix = "Read the failed jobs of that pipeline and fix what made them fail."
            return _entry("ci", _CI_TESTED, smoke_rubric.FAILED, evidence, fix)
    return _entry("ci", _CI_TESTED, smoke_rubric.NOT_TESTABLE, evidence)


def _github_ci_entry(rollup: list[RawAPIDict], head: str, ref: PrRef) -> smoke_rubric.Entry:
    """The ``ci`` entry from the required checks GitHub reports at the head, judged as the merge judges them."""
    if not rollup:
        return _entry("ci", _CI_TESTED, smoke_rubric.NOT_TESTABLE, f"no check ran at {head[:12]}")
    evidence = f"required checks {(verdict := github_checks_verdict(rollup))} at {head[:12]} of {ref.slug}"
    match verdict:
        case "green":
            return _entry("ci", _CI_TESTED, smoke_rubric.WORKED, evidence)
        case "failed":
            failing = ", ".join(sorted(github_failing_checks(rollup)))
            fix = "Read the failed checks and fix what made them fail."
            return _entry("ci", _CI_TESTED, smoke_rubric.FAILED, f"{evidence}, failed: {failing}", fix)
    return _entry("ci", _CI_TESTED, smoke_rubric.NOT_TESTABLE, evidence)


def issue_entry(host: CodeHostBackend, ticket: Ticket, *, merged: bool) -> smoke_rubric.Entry:
    """The ``issue-closed`` entry as the forge says it, closing an open smoke issue the merge left behind."""
    try:
        payload = host.get_issue(ticket.issue_url)
    except Exception as exc:
        logger.warning("smoke: the issue %s could not be read", ticket.issue_url, exc_info=True)
        return _entry(
            "issue-closed",
            _CLOSED_TESTED,
            smoke_rubric.BLOCKED,
            f"the forge could not be read: {type(exc).__name__}",
            _READ_FIX,
        )
    match open_state_from_payload(payload):
        case IssueOpenState.CLOSED:
            return _entry("issue-closed", _CLOSED_TESTED, smoke_rubric.WORKED, "closed")
        case IssueOpenState.UNKNOWN:
            evidence = "the forge did not say whether the issue is closed"
            return _entry("issue-closed", _CLOSED_TESTED, smoke_rubric.BLOCKED, evidence, _READ_FIX)
    return _close_the_open_issue(host, ticket.issue_url, payload, merged=merged)


def _close_the_open_issue(host: CodeHostBackend, url: str, payload: object, *, merged: bool) -> smoke_rubric.Entry:
    blocked = smoke_rubric.BLOCKED
    if not merged:
        evidence = "the merge did not happen, so the close was not tested"
        return _entry("issue-closed", _CLOSED_TESTED, blocked, evidence, "Fix the merge entry first.")
    if SMOKE_LABEL not in payload_labels(payload):
        evidence = "open, and not a smoke issue, so it is not closed from here"
        return _entry("issue-closed", _CLOSED_TESTED, blocked, evidence, "Close the issue by hand.")
    rationale = "The smoke run merged and its issue was still open, so the smoke check closed it."
    try:
        close_with_rationale(
            host=host,
            issue_url=url,
            close=IssueClose(rationale, IssueCloseReason.COMPLETED, action="smoke_issue_close"),
        )
    except Exception as exc:
        waits = isinstance(exc, IssueWriteConflictError)
        logger.warning("smoke: the issue %s could not be closed: %s", url, exc, exc_info=not waits)
        evidence = f"still open after the merge, and the close was refused: {exc}"
        return _entry(
            "issue-closed",
            _CLOSED_TESTED,
            blocked,
            evidence,
            "Close the issue by hand and let the factory's account close issues.",
        )
    return _entry("issue-closed", _CLOSED_TESTED, smoke_rubric.WORKED, "open after the merge; the follow-up closed it")


def forge_entries(host: CodeHostBackend, ticket: Ticket) -> tuple[smoke_rubric.Entry, ...]:
    """The rows only the merge request can answer, read from the forge after the merge."""
    pull_request = PullRequest.objects.filter(ticket=ticket).order_by("-pk").first()
    url = pull_request.url if pull_request is not None else ""
    if (ref := pr_ref_from_url(url)) is None:
        missing = "the ticket has no merge request to ask the forge about"
        opened = _entry("gitlab-merge-request", _OPENED_TESTED, smoke_rubric.FAILED, missing, "Open the merge request.")
        merge = _entry("merge", _MERGE_TESTED, smoke_rubric.BLOCKED, missing, "Open the merge request first.")
        ci = _entry("ci", _CI_TESTED, smoke_rubric.NOT_TESTABLE, "no merge request, so no head pipeline")
    else:
        (opened, merge), ci = _merge_request_entries(host, url, ref), ci_entry(host, ref)
    return opened, ci, merge, issue_entry(host, ticket, merged=merge.result == smoke_rubric.WORKED)


def probe_entries() -> tuple[smoke_rubric.Entry, ...]:
    """One entry per probe of each connector, from what the worker's own run of that probe answered."""
    return tuple(
        smoke_rubric.Entry(
            f"{connector.key}-{row}",
            connector.key,
            f"The {which} probe of the {connector.label} connector on its test stage.",
            (result := connector.run(which)).result,
            result.evidence,
            result.fix,
        )
        for connector in CONNECTORS
        for which, row in smoke_rubric.PROBE_ROWS.items()
    )


def _answer(check_id: str, run: WorkerProbe, context: RunContext) -> ProbeResult:
    try:
        return run(context)
    except Exception as exc:  # a client error can quote the request it sent, so only the type is kept
        logger.warning("smoke: the worker check %s stopped", check_id, exc_info=True)
        return ProbeResult(smoke_rubric.BLOCKED, f"the probe stopped: {type(exc).__name__}", _STOPPED_FIX)


def worker_check_entries(ticket: Ticket) -> tuple[smoke_rubric.Entry, ...]:
    """One entry per check only the worker can run, from its own answer about the run and the places it names."""
    context = RunContext(ticket, asdict(Places.current()))
    checks = {check.id: check for check in CHECKS}
    return tuple(
        smoke_rubric.Entry(
            check_id,
            checks[check_id].capability,
            checks[check_id].safe_object,
            (result := _answer(check_id, run, context)).result,
            result.evidence,
            result.fix,
        )
        for check_id, run in WORKER_CHECKS.items()
    )


@dataclass(slots=True)
class SmokeFollowUpScanner:
    host: CodeHostBackend
    overlay_name: str
    read_rubric: Callable[[], str] = default_rubric
    name: str = field(default="factory_smoke_followup", init=False)

    def scan(self) -> list[ScanSignal]:
        from teatree.smoke.smoke_trigger import start_smoke_for_running_version

        started = start_smoke_for_running_version(self.host, self.overlay_name)
        signals = [signal for issue in open_runs(self.host) if (signal := self._watch(issue)) is not None]
        signals.extend([started] if started is not None else [])
        signals.extend(self._after_the_merge())
        signals.extend(score_runs(self.host, self.overlay_name))
        return signals

    def _watch(self, issue: RawAPIDict) -> ScanSignal | None:
        url, run = web_url_of(issue), run_of(body_of(issue))
        ticket = Ticket.objects.filter(overlay=self.overlay_name, issue_url=url).first()
        if ticket is None:
            return None
        if ticket.extra.get(SMOKE_RUN_KEY) != run:
            ticket.merge_extra(set_keys={SMOKE_RUN_KEY: run})
        if IntakeRefusalNotice.objects.filter(issue_url=url).exists():
            return ScanSignal("smoke_refused", f"smoke run {run} is refused at intake; its own card asks the admins")
        if error := self._stuck(url, ticket):
            _card(run, url, str(issue.get("title") or run), error)
            return ScanSignal("smoke_stuck", f"smoke run {run} is stuck: {error}", {"run": run})
        return None

    @staticmethod
    def _stuck(url: str, ticket: Ticket) -> str:
        fault = KnownIssue.objects.open().filter(fingerprint=claim_fault_fingerprint(url)).first()
        if fault is not None:
            return fault.summary.partition(_CLAIM_CAUSE)[2] or fault.summary
        halted = newest_of(ticket.tasks.filter(status=Task.Status.FAILED))
        if halted is not None:
            return str(halted.attempts.effective().order_by("-pk").values_list("error", flat=True).first() or "")
        last = _last_progress(ticket)
        if last is None or timezone.now() - last < STALL_AFTER:
            return ""
        return f"no task of the run started, ran or ended since {last:%Y-%m-%d %H:%M} UTC"

    def _after_the_merge(self) -> list[ScanSignal]:
        merged = smoke_runs(self.overlay_name).filter(state__in=Ticket.merged_states())
        merged = merged.exclude(extra__has_key="smoke_fixes_filed")
        if not merged.exists():
            return []
        read = smoke_rubric.parse(self.read_rubric())
        signals: list[ScanSignal] = []
        for ticket in merged.filter(**{f"extra__{SMOKE_RUN_KEY}": read.header.run}):
            rubric = (
                _with_the_self_review_checked(ticket, read)
                .with_entries(*forge_entries(self.host, ticket), *probe_entries(), *worker_check_entries(ticket))
                .as_specified(TARGET_IDS)
            )
            filed = [file_fix_ticket(self.host, rubric.header, entry) for entry in rubric.needing_a_fix]
            if not filed:
                self._say_all_green(rubric)
            ticket.merge_extra(
                set_keys={"smoke_fixes_filed": [url for url in filed if url], OUTCOME_KEY: outcome_of(rubric)}
            )
            signals.append(ScanSignal("smoke_scored", f"smoke run {rubric.header.run}: {len(filed)} fix tickets"))
        return signals

    @staticmethod
    def _say_all_green(rubric: smoke_rubric.Rubric) -> None:
        header = rubric.header
        notify_user(
            f"The smoke test {header.run} on {header.instance} passed: "
            f"{rubric.totals[smoke_rubric.WORKED]} checks worked.",
            kind=NotifyKind.INFO,
            idempotency_key=f"factory-smoke-green:{header.run}",
            audience=NotifyAudience.ADMIN_DELIVERY,
        )

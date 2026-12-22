"""The smoke follow-up with a fake forge: one card per stuck run, fix tickets after the merge, nothing ever closed."""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import transaction
from django.utils import timezone

from teatree.core.answering.appliers import apply_answered
from teatree.core.backend_protocols import ROLLUP_QUERY_FAILED, IssueCloseReason
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.fleet.wire import claim_fault_fingerprint
from teatree.core.issue_hygiene import IssueWriteConflictError
from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.modelkit.forge_merge_state import PrMergeState
from teatree.core.models import PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.core.models.blocked_work import CHASE_AFTER
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.transition import TicketTransition
from teatree.core.publishing.deferral import deferral_refusal
from teatree.deployment_mode import MODE_SETTING
from teatree.ops.models import SmokeRunScore
from teatree.scorecard.constants import TICKET_KEY
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import connector_probes, smoke_rubric
from teatree.smoke.smoke_followup import CARD_PREFIX, STALL_AFTER, SmokeFollowUpScanner, apply_answer_row, forge_entries
from teatree.smoke.smoke_rubric import (
    BLOCKED,
    FAILED,
    GUARD_WORDING,
    NOT_TESTABLE,
    WORKED,
    Entry,
    Header,
    ProbeResult,
    Rubric,
)
from teatree.smoke.smoke_scorecard import OUTCOME_KEY, SCORE_MARKER
from teatree.smoke.smoke_ticket import CHECKS, MARKER, SMOKE_LABEL
from teatree.smoke.worker_probes import SMOKE_RUN_KEY
from tests._factory_label_forge_kit import FACTORY as FACTORY_PROJECT
from tests._project_audience_kit import OWNER, project_seen_by

_TOKEN = "glpat-" + "x1y2z3" * 4
_RUN = "smoke-box-a-20261117"
_URL = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/901"
_PR_URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/77"
_HEAD = "h" * 40
_PIPELINE_URL = "https://gitlab.com/example-group/tooling/example-factory/-/pipelines/3088"
_CLAIM_SUMMARY = (
    "Fleet claim for the smoke issue was refused. Create the local clone. "
    "Cause: missing local clone for example-group/tooling/example-factory"
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("private_forge_projects", "smoke_filing_allowed")]


class FakeConnector:
    key, label = "integration", "payment integration"

    def __init__(self, **answers: ProbeResult) -> None:
        self.answers = {
            "read": ProbeResult(WORKED, "read ok"),
            "write-back": ProbeResult(WORKED, "write ok"),
            **answers,
        }
        self.ran: list[str] = []

    def run(self, which: str) -> ProbeResult:
        self.ran.append(which)
        return self.answers[which]


@pytest.fixture(autouse=True)
def the_connector() -> FakeConnector:
    connector = FakeConnector()
    with (
        patch("teatree.smoke.smoke_followup.CONNECTORS", (connector,)),
        patch("teatree.smoke.smoke_followup.WORKER_CHECKS", {}),
        patch("teatree.smoke.smoke_blockers.ensure_clone", return_value=None),
    ):
        yield connector


class FakeHost:
    forge = "gitlab"

    def __init__(self) -> None:
        self.issues: list[dict[str, object]] = [
            {
                "web_url": _URL,
                "title": f"Factory smoke test: {_RUN}",
                "description": f"{MARKER} {_RUN}\n\nthe checks",
                "labels": ["factory::box-a", SMOKE_LABEL],
            }
        ]
        self.created: list[dict[str, object]] = []
        self.closed: list[str] = []
        self.comments: list[tuple[str, str]] = []
        self.issue_state = "closed"
        self.issue_labels = ["factory::box-a", SMOKE_LABEL]
        self.merge = PrMergeState(state="MERGED", merge_commit_oid="c" * 40)
        self.pipelines: list[dict[str, object]] = [
            {"id": 3088, "sha": _HEAD, "status": "success", "web_url": _PIPELINE_URL}
        ]

    def search_open_issues(self, *, query: str, **_: object) -> list[dict[str, object]]:
        return [issue for issue in self.issues if query in str(issue["description"])]

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> dict[str, object]:
        issue = {
            "repo": repo,
            "title": title,
            "description": body,
            "labels": labels,
            "web_url": f"https://example.test/{repo}/-/issues/{len(self.created) + 1}",
        }
        self.created.append(issue)
        self.issues.append(issue)
        return issue

    def get_issue(self, issue_url: str) -> dict[str, object]:
        return {"web_url": issue_url, "state": self.issue_state, "labels": self.issue_labels}

    def fetch_pr_merge_state(self, **_: object) -> PrMergeState:
        return self.merge

    def fetch_live_head_sha(self, **_: object) -> str:
        return _HEAD

    def fetch_required_checks_rollup(self, **_: object) -> list[dict[str, object]]:
        return self.pipelines

    def close_issue(self, **kwargs: object) -> dict[str, object]:
        self.closed.append(str(kwargs))
        return {}

    def post_issue_comment(self, *, issue_url: str, body: str) -> dict[str, object]:
        self.comments.append((issue_url, body))
        return {"id": len(self.comments)}


def _ticket(state: str = Ticket.State.WORK_STARTED) -> Ticket:
    ticket = Ticket.objects.create(
        overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url=_URL, state=state, extra={SMOKE_RUN_KEY: _RUN}
    )
    if state == Ticket.State.MERGED:
        PullRequest.objects.create(
            ticket=ticket,
            overlay=FACTORY_OVERLAY,
            url=_PR_URL,
            repo="example-group/tooling/example-factory",
            iid="77",
            state=PullRequest.State.MERGED,
        )
    return ticket


def _history(ticket: Ticket, *states: str) -> None:
    for state in states:
        TicketTransition.objects.create(ticket=ticket, from_state="x", to_state=state)


def _rubric(*, failed: tuple[str, ...] = (), blocked: tuple[str, ...] = ()) -> str:
    def entry(check) -> Entry:
        result = (
            smoke_rubric.FAILED
            if check.id in failed
            else smoke_rubric.BLOCKED
            if check.id in blocked
            else smoke_rubric.NOT_TESTABLE
            if check.later
            else smoke_rubric.WORKED
        )
        fix = "ask for access" if result in smoke_rubric.NEEDS_FIX else ""
        return Entry(check.id, check.capability, f"tested {check.id}", result, "one line", fix)

    return smoke_rubric.render(Rubric(Header(_RUN, "2026-11-17", "rev-1", "box-a"), tuple(map(entry, CHECKS))))


def _scanner(host: FakeHost, *, rubric: str = "") -> SmokeFollowUpScanner:
    return SmokeFollowUpScanner(host=host, overlay_name=FACTORY_OVERLAY, read_rubric=lambda: rubric)


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=CARD_PREFIX))


def _labels(card: DeferredQuestion) -> list[str]:
    return [option["label"] for option in json.loads(card.options_json)]


def _refuse_the_claim() -> None:
    KnownIssue.objects.record_signal(
        HealthSignal(claim_fault_fingerprint(_URL), KnownIssue.Severity.CRITICAL, _CLAIM_SUMMARY, kind="claim_refused")
    )


def _fail_a_task(error: str) -> None:
    ticket = Ticket.objects.get(issue_url=_URL)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.FAILED)
    TaskAttempt.objects.create(task=task, exit_code=1, error=error)


def _answer(card: DeferredQuestion, text: str) -> DeferredQuestion:
    answered = card.apply_answer(text, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


class TestAStuckRun:
    def test_a_stuck_run_offers_the_fix_ticket_only_where_the_admin_answer_can_file_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(MODE_SETTING, "personal")
        monkeypatch.delenv("FACTORY_AUTOMATIC_ISSUES", raising=False)
        _ticket()
        _fail_a_task("The model route refused the run")
        host = FakeHost()

        with project_seen_by(OWNER, "a-colleague", project=FACTORY_PROJECT):
            assert any(signal.kind == "smoke_stuck" for signal in _scanner(host).scan())
            assert _cards() == []

        with project_seen_by(OWNER, project=FACTORY_PROJECT):
            _scanner(host).scan()
        (card,) = _cards()
        assert _labels(card) == ["File a factory fix ticket", "Not now"]
        assert host.created == []

    def test_a_missing_clone_the_factory_can_make_is_made_and_asks_nobody(self) -> None:
        _ticket()
        _refuse_the_claim()
        host = FakeHost()

        with patch("teatree.smoke.smoke_blockers.ensure_clone", return_value="/clones/example-factory") as ensure:
            _scanner(host).scan()

        assert ensure.call_count == 1
        assert _cards() == []
        assert host.created == []

    def test_a_missing_clone_the_factory_could_not_make_gives_one_card_naming_the_clone_fix(self) -> None:
        _ticket()
        _refuse_the_claim()

        _scanner(FakeHost()).scan()

        (card,) = _cards()
        assert card.dedupe_marker == f"{CARD_PREFIX}{_RUN}"
        assert _labels(card)[0] == "Apply the fix"
        assert "Make the clone on this box." in card.options_json

    def test_a_halted_task_with_no_fix_to_apply_raises_one_card_and_files_nothing_without_an_answer(self) -> None:
        _ticket()
        _fail_a_task("The model route refused the run: access denied.")
        host = FakeHost()

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            _scanner(host).scan()
            _scanner(host).scan()

        (card,) = _cards()
        assert _labels(card) == ["File a factory fix ticket", "Not now"]
        assert card.evidence["quoted"] == "The model route refused the run: access denied."
        assert host.created == []

    def test_the_ask_an_admin_chose_is_filed_once_and_carries_no_token(self) -> None:
        _ticket()
        _fail_a_task(f"The model route refused the run with {_TOKEN}: access denied.")
        host = FakeHost()
        _scanner(host).scan()
        (card,) = _cards()
        assert _TOKEN not in card.evidence["quoted"]
        answered = _answer(card, "File a factory fix ticket")

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            apply_answer_row(answered)
            apply_answer_row(answered)

        (filed,) = host.created
        assert filed["repo"] == FACTORY_PROJECT
        assert _TOKEN not in str(filed["description"])
        assert "access denied" in str(filed["description"])

    def test_an_ask_no_host_could_file_is_not_forgotten(self) -> None:
        _ticket()
        _fail_a_task("The model route refused the run: access denied.")
        _scanner(FakeHost()).scan()
        answered = _answer(_cards()[0], "File a factory fix ticket")

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=None):
            assert apply_answer_row(answered) is False

        answered.refresh_from_db()
        assert answered.applied_at is None

    def test_not_now_files_nothing_and_the_stuck_run_is_asked_again_after_a_day(self) -> None:
        _ticket()
        _fail_a_task("The model route refused the run: access denied.")
        host = FakeHost()
        _scanner(host).scan()
        (card,) = _cards()
        _answer(card, "Not now")

        _scanner(host).scan()
        assert len(_cards()) == 1

        DeferredQuestion.objects.filter(pk=card.pk).update(
            answered_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1)
        )
        _scanner(host).scan()

        assert sorted(row.dedupe_marker for row in _cards()) == [f"{CARD_PREFIX}{_RUN}", f"{CARD_PREFIX}{_RUN}:2"]
        assert host.created == []

    def test_a_card_for_a_fix_the_factory_can_apply_offers_to_apply_it(self) -> None:
        _ticket()
        _refuse_the_claim()

        _scanner(FakeHost()).scan()

        (card,) = _cards()
        assert _labels(card) == ["Apply the fix", "Not now"]

    def test_a_run_whose_tasks_sat_still_past_the_stall_bound_raises_one_card_and_a_busy_one_none(self) -> None:
        ticket = _ticket()
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        _scanner(FakeHost()).scan()
        assert _cards() == []

        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - STALL_AFTER - timedelta(minutes=1))
        _scanner(FakeHost()).scan()

        (card,) = _cards()
        assert "no task of the run started, ran or ended since" in card.evidence["quoted"]

    def test_a_second_tick_adds_no_card(self) -> None:
        _ticket()
        _refuse_the_claim()
        scanner = _scanner(FakeHost())

        scanner.scan()
        scanner.scan()

        assert len(_cards()) == 1

    def test_a_run_that_waits_for_the_admins_start_raises_nothing(self) -> None:
        _ticket()

        assert _scanner(FakeHost()).scan() == []
        assert _cards() == []

    def test_an_open_run_with_an_open_merge_request_closes_nothing(self) -> None:
        ticket = _ticket(Ticket.State.PR_OPENED)
        PullRequest.objects.create(ticket=ticket, overlay=FACTORY_OVERLAY, url=_PR_URL, repo="o/r", iid="77")
        host = FakeHost()

        _scanner(host).scan()

        assert host.closed == []


class TestTheTap:
    @pytest.mark.parametrize(
        ("case", "destination"),
        [("clone", ""), ("factory", FACTORY_PROJECT)],
    )
    def test_each_emitted_choice_acts_on_the_stuck_run(self, case: str, destination: str) -> None:
        _ticket()
        if case == "clone":
            _refuse_the_claim()
        else:
            _fail_a_task("The model route refused the run: access denied.")
        _scanner(FakeHost()).scan()
        (card,) = _cards()
        labels = _labels(card)
        assert labels
        for label in labels:
            host = FakeHost()
            with (
                transaction.atomic(),
                patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host),
                patch("teatree.smoke.smoke_blockers.ensure_clone", return_value="/clones/example-factory") as ensure,
            ):
                _answer(card, label)
                assert apply_answered(question_ids=[card.pk]) == 1
                assert apply_answered(question_ids=[card.pk]) == 0
                match label:
                    case "Not now":
                        assert not host.created
                        assert not ensure.called
                        DeferredQuestion.objects.filter(pk=card.pk).update(
                            answered_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1)
                        )
                        ensure.return_value = None
                        _scanner(host).scan()
                        assert len(_cards()) == 2
                    case "Apply the fix":
                        assert ensure.call_count == 1
                        assert not host.created
                    case "File a factory fix ticket":
                        assert [issue["repo"] for issue in host.created] == [destination]
                        assert not ensure.called
                    case _:
                        pytest.fail(f"No smoke outcome for {label}")
                transaction.set_rollback(True)
            card.refresh_from_db()

    def test_unrecognized_smoke_answer_cannot_be_recorded_as_applied(self) -> None:
        card = self._stuck_card()
        _answer(card, "Do another thing")
        assert apply_answered(question_ids=[card.pk]) == 0
        card.refresh_from_db()
        assert card.applied_at is None

    def _stuck_card(self) -> DeferredQuestion:
        _ticket()
        _refuse_the_claim()
        _scanner(FakeHost()).scan()
        return _cards()[0]

    def test_the_recorded_fix_is_retried_after_clone_creation_fails(self) -> None:
        answered = _answer(self._stuck_card(), "Apply the fix")

        with patch(
            "teatree.smoke.smoke_blockers.ensure_clone", side_effect=[None, "/clones/example-factory"]
        ) as ensure:
            assert apply_answered(question_ids=[answered.pk]) == 0
            answered.refresh_from_db()
            assert answered.applied_at is None
            assert apply_answered(question_ids=[answered.pk]) == 1
            assert apply_answered(question_ids=[answered.pk]) == 0

        assert ensure.call_count == 2

    def test_apply_the_fix_runs_the_fixer_exactly_once(self) -> None:
        answered = _answer(self._stuck_card(), "Apply the fix")

        with patch("teatree.smoke.smoke_blockers.ensure_clone", return_value="/clones/example-factory") as ensure:
            assert apply_answer_row(answered) is True
            assert apply_answer_row(answered) is False

        assert ensure.call_count == 1

    def test_apply_the_fix_with_the_admins_words_after_it_runs_the_fixer(self) -> None:
        answered = _answer(self._stuck_card(), "Apply the fix")
        answered.answer_text = qualified_answer("Apply the fix", "Yes, apply the fix please")
        answered.save(update_fields=["answer_text"])

        with patch("teatree.smoke.smoke_blockers.ensure_clone", return_value="/clones/example-factory") as ensure:
            assert apply_answer_row(answered) is True

        assert ensure.call_count == 1

    def test_the_fix_ticket_carries_the_known_fix_and_is_filed_once_in_the_factory_project(self) -> None:
        _ticket()
        _fail_a_task("no entry host-factory-gitlab-owner-pool in Secret Manager")
        _scanner(FakeHost()).scan()
        (card,) = _cards()
        assert _labels(card) == ["File a factory fix ticket", "Not now"]
        answered = _answer(card, "File a factory fix ticket")
        host = FakeHost()

        with patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host):
            apply_answer_row(answered)
            apply_answer_row(answered)

        (filed,) = host.created
        assert (filed["repo"], filed["labels"]) == (FACTORY_PROJECT, [])
        assert "What is known: Create the owner pool secret in Secret Manager" in str(filed["description"])

    def test_every_entry_that_did_not_work_opens_one_fix_ticket_and_a_second_tick_opens_none(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()
        scanner = _scanner(host, rubric=_rubric(failed=("gitlab-read",), blocked=("slack-write",)))

        scanner.scan()
        scanner.scan()

        assert len(host.created) == 2
        assert {tuple(issue["labels"]) for issue in host.created} == {("factory::box-a",)}
        assert SMOKE_LABEL not in {label for issue in host.created for label in issue["labels"]}
        assert all(f"factory-smoke-fix: {_RUN}/" in str(issue["description"]) for issue in host.created)
        assert "ask for access" in str(host.created[0]["description"])
        assert host.closed == []

    def test_a_run_merged_by_hand_and_already_past_the_merge_is_still_graded(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.DELIVERED)
        host = FakeHost()

        _scanner(host, rubric=_rubric(failed=("gitlab-read",))).scan()

        assert [str(issue["title"]).rsplit("(", 1)[-1] for issue in host.created] == ["gitlab-read)"]

    def test_the_rubric_is_read_once_a_pass_and_only_while_a_merged_run_waits_to_be_graded(self) -> None:
        reads: list[str] = []

        def read() -> str:
            reads.append(_RUN)
            return _rubric()

        scanner = SmokeFollowUpScanner(host=FakeHost(), overlay_name=FACTORY_OVERLAY, read_rubric=read)
        scanner.scan()
        nothing_waits = len(reads)
        for run in ("smoke-box-a-20261101", "smoke-box-a-20261102", _RUN):
            Ticket.objects.create(
                overlay=FACTORY_OVERLAY,
                issue_url=f"{_URL}{run}",
                state=Ticket.State.DELIVERED,
                extra={SMOKE_RUN_KEY: run},
            )
        scanner.scan()

        assert (nothing_waits, len(reads)) == (0, 1)
        assert Ticket.objects.filter(extra__has_key="smoke_fixes_filed").get().extra[SMOKE_RUN_KEY] == _RUN

    def test_a_target_row_that_did_not_work_is_no_fault_and_files_no_fix_ticket(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()

        _scanner(host, rubric=_rubric(failed=("gitlab-read", "mail"), blocked=("notion-personal",))).scan()

        ticket.refresh_from_db()
        assert [str(issue["title"]).rsplit("(", 1)[-1] for issue in host.created] == ["gitlab-read)"]
        assert (ticket.extra[OUTCOME_KEY]["totals"][FAILED], ticket.extra[OUTCOME_KEY]["totals"][BLOCKED]) == (1, 0)

    def test_a_row_that_stays_red_keeps_the_open_fix_issue_of_an_earlier_run_of_its_box(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()
        for box in ("box-a", "box-b"):
            host.issues.append(
                {
                    "web_url": f"https://example.test/{box}",
                    "description": f"factory-smoke-fix: smoke-{box}-20261110/git",
                }
            )

        _scanner(host, rubric=_rubric(failed=("git", "gitlab-read"))).scan()

        assert [str(issue["title"]).rsplit("(", 1)[-1] for issue in host.created] == ["gitlab-read)"]

    def test_a_rubric_of_an_earlier_run_files_nothing_yet(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()

        _scanner(host, rubric=_rubric(failed=("git",)).replace(_RUN, "smoke-box-a-20261116")).scan()

        assert host.created == []

    def test_all_green_posts_one_line_and_files_and_closes_nothing(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()
        scanner = _scanner(host, rubric=_rubric())

        with (
            patch("teatree.smoke.smoke_followup.notify_user") as notify,
            patch("teatree.smoke.smoke_followup.close_with_rationale") as close,
        ):
            scanner.scan()
            scanner.scan()

        assert notify.call_count == 1
        assert notify.call_args.kwargs["idempotency_key"] == f"factory-smoke-green:{_RUN}"
        assert (host.created, host.closed) == ([], [])
        close.assert_not_called()

    def test_the_self_review_entry_fails_when_the_self_review_ran_after_the_merge_request_opened(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.PR_OPENED, Ticket.State.SELF_REVIEWED)
        host = FakeHost()

        with patch("teatree.smoke.smoke_followup.notify_user") as notify:
            _scanner(host, rubric=_rubric()).scan()

        (issue,) = host.created
        assert "code-review" in str(issue["title"])
        notify.assert_not_called()

    def test_a_rubric_row_under_the_old_review_id_is_replaced_not_doubled(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.PR_OPENED, Ticket.State.SELF_REVIEWED)
        host = FakeHost()
        legacy = _rubric(failed=("code-review",)).replace("| code-review |", "| self-review |")

        with patch("teatree.smoke.smoke_followup.notify_user"):
            _scanner(host, rubric=legacy).scan()

        (issue,) = host.created
        assert "code-review" in str(issue["title"])

    def test_the_code_review_report_row_says_it_held_when_the_review_came_before_the_merge_request(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        at_the_head = _rubric().replace(
            "| code-review | review | tested code-review | worked |",
            "| code-review | review | tested code-review | not testable yet |",
        )
        assert "| code-review | review | tested code-review | not testable yet |" in at_the_head
        seen: list[Rubric] = []

        with patch("teatree.smoke.smoke_followup.outcome_of", side_effect=lambda rubric: seen.append(rubric) or {}):
            _scanner(FakeHost(), rubric=at_the_head).scan()

        (final,) = seen
        (entry,) = [entry for entry in final.entries if entry.id == "code-review"]
        assert (entry.result, entry.evidence) == (
            WORKED,
            "the ticket's history shows the code review before the merge request opened",
        )

    def test_the_run_is_scored_on_its_ticket_once_the_ticket_card_is_stored(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()
        scanner = _scanner(host, rubric=_rubric(failed=("gitlab-read",)))

        scanner.scan()
        ticket.refresh_from_db()
        waiting = (ticket.extra[OUTCOME_KEY]["totals"][smoke_rubric.FAILED], list(host.comments))
        ticket.merge_extra(
            set_keys={
                TICKET_KEY: {
                    "cost_usd": 3.0,
                    "elapsed_hours": 1.5,
                    "failed": 0,
                    "backward": 0,
                    "repeated": 0,
                    "stranded": [],
                    "human_touches": [],
                }
            }
        )
        signals = scanner.scan()
        scanner.scan()

        assert waiting == (1, [])
        [(url, body)] = host.comments
        assert url == _URL
        assert f"{SCORE_MARKER} {_RUN}" in body
        assert [signal.kind for signal in signals] == ["smoke_score"]
        assert SmokeRunScore.objects.get().run == _RUN

    def test_a_worker_probe_that_raises_is_a_blocked_entry_naming_only_the_exception_type(self) -> None:
        def raising(_context: object) -> ProbeResult:
            msg = "invented message the entry must not carry"
            raise RuntimeError(msg)

        seen: list[Rubric] = []
        with (
            patch("teatree.smoke.smoke_followup.WORKER_CHECKS", {"loops": raising}),
            patch("teatree.smoke.smoke_followup.outcome_of", side_effect=lambda rubric: seen.append(rubric) or {}),
        ):
            self._after_a_merge(FakeHost()).scan()

        (entry,) = [entry for entry in seen[0].entries if entry.id == "loops"]
        assert (entry.result, entry.evidence) == (BLOCKED, "the probe stopped: RuntimeError")

    def test_a_forge_read_that_raises_names_only_the_exception_type_in_the_merge_entry(self) -> None:
        host = FakeHost()

        def unreadable(**_: object) -> PrMergeState:
            msg = "invented transport message the entry must not carry"
            raise ConnectionError(msg)

        host.fetch_pr_merge_state = unreadable
        self._after_a_merge(host).scan()

        (issue,) = [issue for issue in host.created if "(merge)" in str(issue["title"])]
        assert "the forge could not be read: ConnectionError" in str(issue["description"])
        assert "invented transport message" not in str(issue["description"])

    def test_a_failed_row_the_run_wrote_with_guard_wording_files_its_issue_without_it(self) -> None:
        ticket = _ticket(Ticket.State.MERGED)
        _history(ticket, Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        host = FakeHost()
        worded = _rubric(failed=("gitlab-read",)).replace(
            "| tested gitlab-read | failed | one line | ask for access |",
            f"| tested gitlab-read | failed | invented {GUARD_WORDING[0]} | invented {GUARD_WORDING[1]} |",
        )
        assert GUARD_WORDING[0] in worded

        _scanner(host, rubric=worded).scan()

        (issue,) = host.created
        assert [phrase for phrase in GUARD_WORDING if phrase in str(issue["description"]).casefold()] == []

    def _after_a_merge(self, host: FakeHost) -> SmokeFollowUpScanner:
        _history(_ticket(Ticket.State.MERGED), Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)
        return _scanner(host, rubric=_rubric())

    def test_a_merge_request_the_forge_does_not_call_merged_fails_the_merge_entry(self) -> None:
        host = FakeHost()
        host.merge = PrMergeState(state="OPEN", merge_commit_oid="")

        with patch("teatree.smoke.smoke_followup.notify_user") as notify:
            self._after_a_merge(host).scan()

        (issue,) = host.created
        assert "(merge)" in str(issue["title"])
        notify.assert_not_called()

    def test_an_issue_the_merge_left_open_is_closed_through_the_one_close_verb_and_its_entry_worked(self) -> None:
        host = FakeHost()
        host.issue_state = "opened"
        scanner = self._after_a_merge(host)
        seen: list[Rubric] = []

        with (
            patch("teatree.smoke.smoke_followup.close_with_rationale") as close,
            patch("teatree.smoke.smoke_followup.outcome_of", side_effect=lambda rubric: seen.append(rubric) or {}),
        ):
            scanner.scan()
            scanner.scan()

        close.assert_called_once()
        assert close.call_args.kwargs["issue_url"] == _URL
        assert close.call_args.kwargs["close"].reason is IssueCloseReason.COMPLETED
        assert deferral_refusal(close.call_args.kwargs["close"].rationale) is None
        assert host.created == []
        (entry,) = [entry for entry in seen[0].entries if entry.id == "issue-closed"]
        assert (entry.result, entry.fix) == (WORKED, "")
        assert "closing keyword" not in entry.evidence

    def test_the_close_is_limited_to_smoke_issues(self) -> None:
        host = FakeHost()
        host.issue_state = "opened"
        host.issue_labels = []

        with patch("teatree.smoke.smoke_followup.close_with_rationale") as close:
            self._after_a_merge(host).scan()

        close.assert_not_called()
        (issue,) = host.created
        assert "(issue-closed)" in str(issue["title"])

    def test_a_close_the_forge_refuses_blocks_the_entry_and_names_the_refusal(self) -> None:
        host = FakeHost()
        host.issue_state = "opened"

        with patch(
            "teatree.smoke.smoke_followup.close_with_rationale", side_effect=IssueWriteConflictError("no close right")
        ):
            self._after_a_merge(host).scan()

        (issue,) = host.created
        assert "no close right" in str(issue["description"])
        assert host.closed == []

    def test_an_issue_the_merge_closed_is_left_alone_and_both_entries_work(self) -> None:
        host = FakeHost()

        with (
            patch("teatree.smoke.smoke_followup.notify_user") as notify,
            patch("teatree.smoke.smoke_followup.close_with_rationale") as close,
        ):
            self._after_a_merge(host).scan()

        close.assert_not_called()
        assert host.created == []
        assert notify.call_count == 1

    def test_the_integration_rows_come_from_the_workers_own_run_of_each_probe_once_per_run(
        self, the_connector: FakeConnector
    ) -> None:
        the_connector.answers["write-back"] = ProbeResult(FAILED, "the write was refused: status 400", "repair it")
        the_connector.answers["read"] = ProbeResult(BLOCKED, "no clone", "make the clone")
        host = FakeHost()
        scanner = self._after_a_merge(host)

        with patch("teatree.smoke.smoke_followup.notify_user") as notify:
            scanner.scan()
            scanner.scan()

        titles = sorted(str(issue["title"]) for issue in host.created)
        assert [title.rsplit("(", 1)[1] for title in titles] == ["integration-read)", "integration-write)"]
        assert "the write was refused: status 400" in str(host.created[1]["description"])
        assert the_connector.ran == ["read", "write-back"]
        notify.assert_not_called()

    def test_a_check_only_the_worker_can_run_fills_its_row_from_the_workers_own_answer(self) -> None:
        host = FakeHost()
        answer = ProbeResult(BLOCKED, "no user token on this host", "store the user token")
        checks = {"slack-read-user-token": lambda context: answer}

        with (
            patch("teatree.smoke.smoke_followup.WORKER_CHECKS", checks),
            patch("teatree.smoke.smoke_followup.notify_user") as notify,
        ):
            self._after_a_merge(host).scan()

        (issue,) = host.created
        assert "(slack-read-user-token)" in str(issue["title"])
        assert "no user token on this host" in str(issue["description"])
        notify.assert_not_called()


class TestTheRowsOnlyTheMergeRequestCanAnswer:
    def _rows(self, host: FakeHost) -> dict[str, Entry]:
        ticket = _ticket(Ticket.State.MERGED)
        return {entry.id: entry for entry in forge_entries(host, ticket)}

    def test_a_merged_merge_request_with_a_green_head_pipeline_fills_both_rows_worked(self) -> None:
        rows = self._rows(FakeHost())

        assert (rows["gitlab-merge-request"].result, rows["ci"].result) == (WORKED, WORKED)
        assert _PR_URL in rows["gitlab-merge-request"].evidence
        assert _PIPELINE_URL in rows["ci"].evidence
        assert rows["ci"].capability == "ci"

    def test_a_failed_head_pipeline_files_one_ci_fix_ticket_naming_the_pipeline(self) -> None:
        host = FakeHost()
        host.pipelines[0]["status"] = "failed"
        _history(_ticket(Ticket.State.MERGED), Ticket.State.SELF_REVIEWED, Ticket.State.PR_OPENED)

        with patch("teatree.smoke.smoke_followup.notify_user") as notify:
            _scanner(host, rubric=_rubric()).scan()

        (issue,) = host.created
        assert "(ci)" in str(issue["title"])
        assert _PIPELINE_URL in str(issue["description"])
        notify.assert_not_called()

    def test_no_pipeline_at_the_head_leaves_the_ci_row_not_testable_and_files_nothing(self) -> None:
        host = FakeHost()
        host.pipelines[0]["sha"] = "o" * 40

        assert self._rows(host)["ci"].result == NOT_TESTABLE

    def test_pipelines_the_forge_cannot_list_block_the_ci_row_rather_than_reading_as_not_testable(self) -> None:
        host = FakeHost()
        host.pipelines = [ROLLUP_QUERY_FAILED]

        assert self._rows(host)["ci"].result == BLOCKED

    def test_a_merge_request_the_forge_cannot_read_blocks_both_rows(self) -> None:
        host = FakeHost()
        host.merge = PrMergeState(state="", merge_commit_oid="")

        rows = self._rows(host)

        assert (rows["gitlab-merge-request"].result, rows["merge"].result) == (BLOCKED, BLOCKED)

    def test_a_ticket_with_no_merge_request_fails_the_merge_request_row(self) -> None:
        ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url=_URL, state=Ticket.State.MERGED
        )

        rows = {entry.id: entry for entry in forge_entries(FakeHost(), ticket)}

        assert (rows["gitlab-merge-request"].result, rows["ci"].result) == (FAILED, NOT_TESTABLE)

    def test_the_rows_the_follow_up_fills_are_exactly_the_rows_the_ticket_leaves_until_after_the_merge(self) -> None:
        forge = {entry.id for entry in forge_entries(FakeHost(), _ticket(Ticket.State.MERGED))}
        probes = {
            f"{connector.key}-{row}"
            for connector in connector_probes.CONNECTORS
            for row in smoke_rubric.PROBE_ROWS.values()
        }

        assert forge | probes | set(connector_probes.WORKER_CHECKS) == {
            check.id for check in CHECKS if check.after_merge
        }

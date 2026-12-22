"""Tests for :class:`AutoReviewDispatch` — the auto-review-dispatch ledger + task factory."""

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from django.utils import timezone

from teatree.agents.envelope_contract import envelope_example
from teatree.agents.result_schema import RESULT_JSON_SCHEMA, JSONSchema, ReviewVerdictEnvelope
from teatree.agents.review_verdict_brief import review_verdict_return_lines
from teatree.agents.session_lineage import resume_session_id
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.review_contract import ENVELOPE_FINDINGS_RULE
from teatree.core.models import (
    AutoReviewDispatch,
    Finding,
    MRReviewLock,
    ReviewHoldDisposition,
    ReviewVerdict,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.auto_review_dispatch import LOOP_SCANNER_HOLDER, build_review_contract
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim

REVIEWING_PHASE = "reviewing"

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

SLUG = "souliane/teatree"
HEAD = "feedfacecafebabe1234567890abcdef12345678"
NEW_HEAD = "0123456789abcdef0123456789abcdef01234567"
URL = f"https://github.com/{SLUG}/pull/33"


class TestEnqueueCreatesClaimableTask:
    def test_first_enqueue_creates_one_pending_reviewing_task(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task is not None
        task = row.task
        assert task.phase == "reviewing"
        assert task.status == Task.Status.PENDING
        assert task.ticket.role == Ticket.Role.REVIEWER
        assert task.ticket.issue_url == URL

    def test_task_execution_reason_carries_the_return_envelope_contract(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task is not None
        reason = row.task.execution_reason
        # corr-11: the headless reviewer RETURNS the verdict envelope; it must
        # NOT be told to run the shell-only `t3 <overlay> review record`.
        assert "review_verdict" in reason
        assert "Do NOT run `t3 <overlay> review record`" in reason
        assert HEAD in reason

    def test_blank_slug_or_head_does_not_enqueue(self) -> None:
        assert AutoReviewDispatch.enqueue(slug="", pr_id=1, head_sha=HEAD) is None
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=1, head_sha="") is None
        assert Task.objects.count() == 0

    def test_str_renders_slug_pr_and_short_head(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert row is not None
        assert str(row) == f"auto-review<{row.pk}:{SLUG}#33@{HEAD[:8]}>"


class TestAShortHeadIsResolvedAgainstTheLivePr:
    @staticmethod
    def _forge(monkeypatch: pytest.MonkeyPatch, answer: str | Exception) -> list[dict[str, object]]:
        reads: list[dict[str, object]] = []

        def fetch_live_head_sha(**kwargs: object) -> str:
            reads.append(kwargs)
            if isinstance(answer, Exception):
                raise answer
            return answer

        backend = SimpleNamespace(fetch_live_head_sha=fetch_live_head_sha)
        monkeypatch.setattr("teatree.core.merge.ci_rollup._code_host_for", lambda *_args, **_kwargs: backend)
        return reads

    @pytest.mark.parametrize("given", [HEAD[:10], HEAD.upper()])
    def test_it_is_recorded_and_briefed_as_the_full_live_head(
        self, given: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._forge(monkeypatch, HEAD)

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=given, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.head_sha == HEAD
        assert row.task is not None
        assert f'"reviewed_sha": "{HEAD}"' in row.task.execution_reason

    def test_a_full_head_is_recorded_without_reading_the_forge(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reads = self._forge(monkeypatch, NEW_HEAD)

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.head_sha == HEAD
        assert reads == []

    @pytest.mark.parametrize(
        ("given", "answer"),
        [
            pytest.param(HEAD[:10], NEW_HEAD, id="another-commit"),
            pytest.param(HEAD[:10], OSError("forge down"), id="unreadable"),
            pytest.param(HEAD[:10], HEAD[:10], id="abbreviated-forge-head"),
            pytest.param(f"{HEAD}0", HEAD, id="assertion-longer-than-forge-head"),
        ],
    )
    def test_a_head_the_pr_does_not_confirm_is_refused_naming_it_and_records_nothing(
        self, given: str, answer: str | Exception, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._forge(monkeypatch, answer)

        with pytest.raises(ValueError, match=rf"{SLUG}#33.*{given}"):
            AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=given, pr_url=URL, overlay="teatree")

        assert AutoReviewDispatch.objects.count() == 0
        assert Task.objects.count() == 0

    @pytest.mark.parametrize("answer", [HEAD, HEAD.upper()], ids=["lowercase", "uppercase"])
    def test_arming_the_short_then_the_full_head_is_one_claim_and_one_task(
        self, answer: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._forge(monkeypatch, answer)

        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD[:10], pr_url=URL, overlay="teatree")
        assert MRReviewLock.resolve(slug=SLUG, pr_id=33, holder=LOOP_SCANNER_HOLDER)
        second = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert first is not None
        assert second is None
        assert AutoReviewDispatch.objects.count() == 1
        assert Task.objects.filter(phase=REVIEWING_PHASE).count() == 1


class TestDedupPerHead:
    def test_live_self_pr_claim_blocks_headless_dispatch(self) -> None:
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=33, head_sha=HEAD) is not None

        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None

    @pytest.mark.parametrize("attempts", [1, MAX_DISPATCH_ATTEMPTS])
    def test_expired_self_pr_claim_does_not_block_headless_dispatch(self, attempts: int) -> None:
        marker = SelfPrReviewClaim.claim(slug=SLUG, pr_id=33, head_sha=HEAD)
        assert marker is not None
        SelfPrReviewClaim.objects.filter(pk=marker.pk).update(
            deadline=timezone.now() - dt.timedelta(minutes=1), attempts=attempts
        )

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task is not None

    def test_resolved_self_pr_review_does_not_block_headless_evidence_producer(self) -> None:
        marker = SelfPrReviewClaim.claim(slug=SLUG, pr_id=33, head_sha=HEAD)
        assert marker is not None
        assert SelfPrReviewClaim.mark_resolved(slug=SLUG, pr_id=33, head_sha=HEAD)

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task is not None
        assert row.task.phase == REVIEWING_PHASE

    def test_enqueue_reuses_the_review_the_factory_armed_for_its_own_pr(self) -> None:
        ticket = Ticket.objects.create(issue_url=URL, overlay="teatree", role=Ticket.Role.REVIEWER)
        ticket.merge_extra(set_keys={"reviewed_sha": HEAD})
        existing = ticket.schedule_review()
        SelfPrReviewClaim.objects.create(
            slug=SLUG, pr_id=6230, head_sha=HEAD, task=existing, deadline=timezone.now() - dt.timedelta(hours=1)
        )

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task_id == existing.pk
        assert Task.objects.filter(ticket=ticket, phase="reviewing").count() == 1

    def test_a_review_task_somebody_queued_is_not_the_dispatched_review(self) -> None:
        ticket = Ticket.objects.create(issue_url=URL, overlay="teatree", role=Ticket.Role.REVIEWER)
        ticket.merge_extra(set_keys={"reviewed_sha": HEAD})
        queued = ticket.schedule_review()

        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=6230, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is None or row.task_id != queued.pk

    def test_second_enqueue_same_head_returns_none_and_creates_no_second_task(self) -> None:
        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        second = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert first is not None
        assert second is None
        assert AutoReviewDispatch.objects.count() == 1
        assert Task.objects.filter(phase="reviewing").count() == 1

    def test_new_head_while_prior_review_in_flight_does_not_rearm(self) -> None:
        # The MRReviewLock is keyed on the MR, not the head — a fresh
        # push while the prior review hasn't concluded must not arm a SECOND,
        # concurrent reviewer for the new head.
        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        rearmed = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=NEW_HEAD, pr_url=URL, overlay="teatree")

        assert first is not None
        assert rearmed is None
        assert AutoReviewDispatch.objects.count() == 1
        assert Task.objects.filter(phase="reviewing").count() == 1

    def test_new_head_rearms_once_the_prior_review_has_resolved(self) -> None:
        AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        MRReviewLock.resolve(slug=SLUG, pr_id=33, holder=LOOP_SCANNER_HOLDER)

        rearmed = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=NEW_HEAD, pr_url=URL, overlay="teatree")

        assert rearmed is not None
        assert rearmed.task is not None
        assert AutoReviewDispatch.objects.count() == 2
        assert Task.objects.filter(phase="reviewing").count() == 2

    def test_re_enqueue_same_head_after_resolve_is_still_a_dedup_no_op(self) -> None:
        # A fresh lock acquire alone isn't enough to rearm — the AutoReviewDispatch
        # row's own (slug, pr_id, head_sha) uniqueness still dedups a re-enqueue on
        # the EXACT same head, even once the lock has resolved and become acquirable.
        AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        MRReviewLock.resolve(slug=SLUG, pr_id=33, holder=LOOP_SCANNER_HOLDER)

        second = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert second is None
        assert AutoReviewDispatch.objects.count() == 1
        assert Task.objects.filter(phase="reviewing").count() == 1

    def test_distinct_prs_are_independent(self) -> None:
        AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        other = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=6231, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert other is not None
        assert Task.objects.filter(phase="reviewing").count() == 2


class TestReviewContract:
    def test_contract_instructs_returning_the_verdict_envelope(self) -> None:
        contract = build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL)
        assert "review_verdict" in contract
        assert "merge_safe" in contract
        assert HEAD in contract

    def test_contract_forbids_the_shell_record_cli(self) -> None:
        contract = build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL)
        assert "Do NOT run `t3 <overlay> review record`" in contract


#: Phrasings that assert the reviewing phase cannot shell out. Each is a claim
#: :func:`tools_for_phase` is the authority on, so any of them appearing while
#: the table grants ``shell`` is the drift :class:`TestContractMatchesPhaseToolGrant` pins.
SHELL_DENIAL_PHRASINGS = (
    "no shell",
    "shell denied",
    "denied the shell",
    "shell is denied",
    "without a shell",
    "no bash",
    "cannot shell out",
)


def _reviewing_capability_claims() -> dict[str, str]:
    """Every prose surface that tells a reviewing-phase agent what it may call."""
    return {
        "stamped execution_reason contract": build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL),
        "build_review_contract docstring": build_review_contract.__doc__ or "",
        "ReviewVerdictEnvelope docstring": ReviewVerdictEnvelope.__doc__ or "",
        # The block the headless brief actually appends. Absent from this set it
        # kept telling reviewers "this phase has no shell".
        "headless reviewing brief lines": "\n".join(review_verdict_return_lines("")),
    }


class TestContractMatchesPhaseToolGrant:
    """The reviewer's brief may never deny a capability ``phase_tools`` grants.

    Wrote "this phase has no shell" into the contract when it was true;
    an earlier change granted every verdict-producing review phase the shell 17 days later
    and left the prose. A reviewer that believes its brief will not check out
    the reviewed head or run the tests, so the claim and the grant are pinned
    to each other here rather than to a fixed sentence.
    """

    def test_reviewing_phase_is_granted_the_shell(self) -> None:
        assert "shell" in tools_for_phase(REVIEWING_PHASE)

    def test_no_capability_claim_denies_the_granted_shell(self) -> None:
        if "shell" not in tools_for_phase(REVIEWING_PHASE):
            pytest.skip("phase_tools no longer grants the shell — the denial prose would be truthful")
        offenders = [
            (surface, phrasing)
            for surface, text in _reviewing_capability_claims().items()
            for phrasing in SHELL_DENIAL_PHRASINGS
            if phrasing in text.lower()
        ]
        assert not offenders, (
            f"tools_for_phase({REVIEWING_PHASE!r}) grants the shell, but these surfaces deny it: {offenders}"
        )

    def test_contract_directs_the_reviewer_to_the_sanctioned_checkout(self) -> None:
        contract = build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL)
        assert "t3 review checkout" in contract

    def test_contract_names_the_sanctioned_test_runner_not_just_the_obligation(self) -> None:
        """An unnamed runner is what sent a cold reviewer to a hand-rolled pytest."""
        contract = build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL)
        assert "run tests" in contract

    def test_contract_states_maker_checker_as_the_reason_for_the_record_ban(self) -> None:
        contract = build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL)
        assert "maker" in contract.lower()


#: Phrasings that tie ``findings`` exclusively to a blocking verdict. Read as an
#: instruction, each licenses an empty array on a pass — the disposal the review
#: skill reserves for the colleague-facing lane, where noise costs credibility,
#: and forbids in the envelope, where nothing is published and an omission is a
#: lost record.
FINDINGS_ONLY_WHEN_BLOCKING_PHRASINGS = (
    'with a "findings" array when blocking',
    "with a `findings` array when blocking",
    "with the blocking findings",
    "findings array when blocking",
    "findings only when blocking",
    "findings when you block",
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REVIEWER_AGENT_MD = REPO_ROOT / "agents" / "reviewer.md"
REVIEW_SKILL_MD = REPO_ROOT / "skills" / "review" / "SKILL.md"


def _normalized(text: str) -> str:
    """Collapse every whitespace run so a line-wrapped rendering still matches."""
    return " ".join(text.split())


def _schema_node(*path: str) -> JSONSchema:
    """Walk :data:`RESULT_JSON_SCHEMA` down *path*, keeping the untyped blob navigable."""
    node = RESULT_JSON_SCHEMA
    for key in path:
        node = cast("JSONSchema", node[key])
    return node


def _code_owned_reviewer_briefs() -> dict[str, str]:
    """The reviewer-facing briefs this repo renders, each of which must carry the rule."""
    return {
        "stamped execution_reason contract": build_review_contract(slug=SLUG, pr_id=1, head_sha=HEAD, pr_url=URL),
        "headless reviewing brief lines": "\n".join(review_verdict_return_lines("")),
        "reviewer agent definition": REVIEWER_AGENT_MD.read_text(encoding="utf-8"),
    }


def _findings_prose_surfaces() -> dict[str, str]:
    """Every surface that tells a reviewer what belongs in ``findings`` — briefs and doctrine alike."""
    return {
        **_code_owned_reviewer_briefs(),
        "review skill": REVIEW_SKILL_MD.read_text(encoding="utf-8"),
        "ReviewVerdictEnvelope docstring": ReviewVerdictEnvelope.__doc__ or "",
        "review_verdict JSON schema": json.dumps(_schema_node("properties", "review_verdict")),
    }


class TestFindingsAreARecordNotABlockingArtifact:
    """Every reviewer-facing brief renders one shared findings rule, and none contradicts it.

    The brief reaches the reviewer before the skill does — it is stamped into
    ``execution_reason`` and read first — so a brief that says the opposite of
    the skill wins on ordering. Pinning the briefs to :data:`ENVELOPE_FINDINGS_RULE`
    binds them to one another and to the skill's envelope-lane doctrine, rather
    than to a sentence each surface is free to reword on its own.
    """

    def test_no_surface_ties_findings_exclusively_to_blocking(self) -> None:
        offenders = [
            (surface, phrasing)
            for surface, text in _findings_prose_surfaces().items()
            for phrasing in FINDINGS_ONLY_WHEN_BLOCKING_PHRASINGS
            if phrasing in text.lower()
        ]
        assert not offenders, (
            f"findings record what was observed, whatever the verdict, but these surfaces "
            f"tie them to a block: {offenders}"
        )

    def test_every_code_owned_brief_renders_the_shared_rule(self) -> None:
        rule = _normalized(ENVELOPE_FINDINGS_RULE)
        missing = [surface for surface, text in _code_owned_reviewer_briefs().items() if rule not in _normalized(text)]
        assert not missing, f"these reviewer briefs do not render ENVELOPE_FINDINGS_RULE: {missing}"

    def test_the_shared_rule_still_requires_findings_on_a_block(self) -> None:
        lowered = ENVELOPE_FINDINGS_RULE.lower()
        assert "hold" in lowered
        assert "block" in lowered

    def test_the_shared_rule_tells_a_description_or_commit_message_finding_how_to_be_a_nit(self) -> None:
        rule = _normalized(ENVELOPE_FINDINGS_RULE)
        assert "mr_description" in rule
        assert "commit_message" in rule
        assert "no file" in rule
        assert 'a single read-only forge command, "->" and the observed result' in rule
        assert "glab api projects/<id>/merge_requests/<n> -> <result>" in rule

    def test_the_json_schema_lets_a_finding_name_a_commit_message_subject(self) -> None:
        subject = _schema_node(
            "properties", "review_verdict", "properties", "findings", "items", "properties", "subject"
        )
        assert subject["enum"] == ["code", "mr_description", "commit_message"]

    def test_the_shared_rule_reaches_the_reviewer_through_the_stamped_task(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert row is not None
        assert row.task is not None
        assert _normalized(ENVELOPE_FINDINGS_RULE) in _normalized(row.task.execution_reason)

    def test_the_json_schema_teaches_the_rule_to_a_structured_output_model(self) -> None:
        findings = _schema_node("properties", "review_verdict", "properties", "findings")
        assert _normalized(ENVELOPE_FINDINGS_RULE) in _normalized(str(findings["description"]))

    def test_the_worked_envelope_example_does_not_model_an_empty_findings_pass(self) -> None:
        example = envelope_example(REVIEWING_PHASE)["review_verdict"]
        assert example["verdict"] == "merge_safe"
        assert example["findings"], "the example a reviewer copies must not model a pass with nothing recorded"


class TestDispatchedTaskReachesTerminalState:
    """The auto-created Ticket + reviewing Task reach DELIVERED on the happy path.

    The whole point of arming the dispatch is that the enqueued unit can run
    to completion: the reviewer claims the ``Task(phase=reviewing)``, records
    its verdict (stamping ``reviewed_sha`` on the reviewer-role ticket), and
    completing the task short-circuits the ticket to ``REVIEW_DELIVERED`` via
    ``mark_reviewed_externally``. An armed dispatch that never reached a
    terminal state would re-pump the same review forever.
    """

    def test_reviewer_completing_task_short_circuits_ticket_to_review_posted(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert row is not None
        assert row.task is not None
        task = row.task
        ticket = task.ticket
        assert ticket.role == Ticket.Role.REVIEWER
        assert ticket.state == Ticket.State.NOT_STARTED

        # The reviewer records the verdict bound to the reviewed head — the
        # ``review record`` CLI stamps ``reviewed_sha`` on the ticket, which
        # ``mark_reviewed_externally`` persists into ``last_review_state``.
        ticket.merge_extra(set_keys={"reviewed_sha": HEAD})
        from tests.teatree_core.conftest import record_review_context_for_test

        record_review_context_for_test(ticket)

        ReviewVerdict.record(
            pr_id=33, slug=SLUG, reviewed_sha=HEAD, verdict="merge_safe", reviewer_identity="cold-reviewer"
        )
        task.complete_with_attempt()

        ticket.refresh_from_db()
        task.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_DELIVERED
        assert task.status == Task.Status.COMPLETED


class TestStrandedDispatchIsReArmable:
    """The invariant: a head with no verdict and no live reviewing task re-arms.

    ``AutoReviewDispatch`` was a ``get_or_create`` claim with no terminal state,
    no deadline and no reaper, so a reviewing task that died without recording a
    verdict left the row behind and ``enqueue`` returned ``None`` for that head
    forever — the PR became unmergeable until someone force-pushed. Several pull requests were all in exactly
    that state while the sweep declined to act.
    """

    @staticmethod
    def _arm() -> AutoReviewDispatch:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert row is not None
        return row

    @staticmethod
    def _expire(row: AutoReviewDispatch) -> None:
        """Push the claim's deadline into the past — the reviewer never came back."""
        AutoReviewDispatch.objects.filter(pk=row.pk).update(deadline=timezone.now() - dt.timedelta(minutes=1))
        MRReviewLock.objects.filter(slug=SLUG, pr_id=33).update(deadline=timezone.now() - dt.timedelta(minutes=1))

    def test_a_live_claim_still_dedups(self) -> None:
        self._arm()
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None
        assert Task.objects.filter(phase=REVIEWING_PHASE).count() == 1

    def test_an_expired_claim_whose_task_died_re_arms(self) -> None:
        first = self._arm()
        assert first.task is not None
        first.task.status = Task.Status.FAILED
        first.task.save(update_fields=["status"])
        self._expire(first)

        again = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert again is not None, "an expired dispatch whose task died must be re-armable"
        assert again.pk == first.pk, "the re-arm reuses the claim row rather than stacking a duplicate"
        assert again.task is not None
        assert again.task.pk != first.task.pk
        assert again.task.status == Task.Status.PENDING

    def test_re_arming_counts_the_attempt(self) -> None:
        first = self._arm()
        assert first.attempts == 1
        self._expire(first)
        again = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL)
        assert again is not None
        assert again.attempts == 2

    def test_a_permanently_failing_review_stops_re_arming(self) -> None:
        row = self._arm()
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            self._expire(row)
            row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL)
            assert row is not None
        assert row.attempts == MAX_DISPATCH_ATTEMPTS

        self._expire(row)
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None, (
            "the retry budget must bound a permanently-failing review rather than re-arm forever"
        )
        assert Task.objects.filter(phase=REVIEWING_PHASE).count() == MAX_DISPATCH_ATTEMPTS

    def test_a_recorded_pass_is_terminal_and_never_re_arms(self) -> None:
        row = self._arm()
        ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="an-independent-reviewer",
        )
        self._expire(row)

        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None, (
            "a head that already has a passing verdict is spent — re-arming it would be review churn"
        )

    def test_an_expired_claim_with_budget_left_is_not_saturated(self) -> None:
        # The re-armable case: this claim died, but the next sweep will arm it
        # again, so it is not the doctor's business. Saturation is the END of the
        # retry, not any one dead attempt.
        row = self._arm()
        self._expire(row)

        assert row.attempts < MAX_DISPATCH_ATTEMPTS
        assert AutoReviewDispatch.saturated().count() == 0

    def test_saturated_claims_are_reported_for_the_doctor(self) -> None:
        row = self._arm()
        assert AutoReviewDispatch.saturated().count() == 0
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            self._expire(row)
            row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL)
            assert row is not None
        self._expire(row)
        assert AutoReviewDispatch.saturated().count() == 1

    def test_the_last_attempt_is_not_saturated_while_its_deadline_is_still_live(self) -> None:
        # Saturation is "nothing will re-arm this head", not "the budget is spent":
        # the final reviewer is still running and may yet record a verdict, so
        # reporting it to the doctor now would be a false call for a human.
        row = self._arm()
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            self._expire(row)
            row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL)
            assert row is not None

        assert row.attempts == MAX_DISPATCH_ATTEMPTS
        assert row.deadline > timezone.now()
        assert AutoReviewDispatch.saturated().count() == 0


_BLOCKING = Finding(severity="major", kind="blocking", summary="the loop never ends", file="src/a.py", line=3)
_PLAN_ONLY = Finding(severity="major", kind="blocking", summary="the rows grade the plan", basis="planning")
_DESCRIPTION = Finding(
    severity="medium", kind="blocking", summary="the MR description has no closing line", subject="mr_description"
)


class TestAStandingHoldIsAnsweredByOneReviewArmedOverIt:
    """A head whose first review held it gets exactly one more review, assigned an identity no hold carries."""

    @staticmethod
    def _held(*findings: Finding, head: str = HEAD) -> ReviewVerdict:
        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=head, pr_url=URL, overlay="teatree")
        assert first is not None
        assert first.task is not None
        Task.objects.filter(pk=first.task.pk).update(status=Task.Status.COMPLETED)
        return ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=head,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity=assigned_reviewer_identity(33),
            findings=list(findings or (_BLOCKING,)),
        )

    @staticmethod
    def _arm(*, head: str = HEAD) -> AutoReviewDispatch | None:
        return AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=head, pr_url=URL, overlay="teatree")

    @staticmethod
    def _holds_again(hold: ReviewVerdict, answering: AutoReviewDispatch, *findings: Finding) -> ReviewVerdict:
        assert answering.task is not None
        Task.objects.filter(pk=answering.task.pk).update(status=Task.Status.COMPLETED)
        return ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity=f"{assigned_reviewer_identity(33)}-answered-{hold.pk}",
            findings=list(findings or (_BLOCKING,)),
        )

    def test_the_head_is_armed_for_a_review_assigned_an_identity_of_its_own(self) -> None:
        hold = self._held()

        row = self._arm()

        assert row is not None
        assert row.attempts == 2
        assert row.task is not None
        assert row.task.status == Task.Status.PENDING
        identity = f"{assigned_reviewer_identity(33)}-answered-{hold.pk}"
        assert f"ASSIGNED as `{identity}`" in row.task.execution_reason
        assert identity != hold.reviewer_identity
        assert is_independent_reviewer_identity(identity)

    def test_the_armed_review_is_a_conversation_of_its_own(self) -> None:
        self._held()
        first_task = AutoReviewDispatch.objects.get(slug=SLUG, pr_id=33, head_sha=HEAD).task
        assert first_task is not None
        TaskAttempt.objects.create(task=first_task, agent_session_id="11111111-1111-4111-8111-111111111111")

        row = self._arm()

        assert row is not None
        assert row.task is not None
        assert row.task.parent_task is None
        assert row.task.session_id != first_task.session_id
        assert row.task.session_continuation == Task.SessionContinuation.FRESH
        assert resume_session_id(row.task) == ""

    def test_a_second_attempt_on_the_same_head_arms_nothing(self) -> None:
        self._held()
        assert self._arm() is not None

        assert self._arm() is None

        assert Task.objects.filter(phase=REVIEWING_PHASE, status=Task.Status.PENDING).count() == 1

    def test_an_answering_review_that_holds_again_leaves_the_head_with_no_third_review(self) -> None:
        hold = self._held()
        answering = self._arm()
        assert answering is not None
        self._holds_again(hold, answering)
        tasks = Task.objects.filter(phase=REVIEWING_PHASE).count()

        assert self._arm() is None

        assert Task.objects.filter(phase=REVIEWING_PHASE).count() == tasks
        assert AutoReviewDispatch.objects.get(slug=SLUG, pr_id=33, head_sha=HEAD).attempts == 2

    def test_a_hold_recorded_after_the_answering_review_cleared_the_first_arms_no_second_answering_review(self) -> None:
        hold = self._held()
        answering = self._arm()
        assert answering is not None
        passed = ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity=f"{assigned_reviewer_identity(33)}-answered-{hold.pk}",
        )
        ReviewHoldDisposition.record(
            hold=hold,
            clearing_verdict=passed,
            points=[{"index": 0, "classification": "disproved_premise", "citation": "the loop ends at this head"}],
        )
        ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity=f"{assigned_reviewer_identity(33)}-second",
            findings=[_BLOCKING],
        )

        assert self._arm() is None

    def test_a_head_that_spent_its_retries_stays_resolved_and_is_not_reported_saturated(self) -> None:
        self._held()
        AutoReviewDispatch.objects.filter(slug=SLUG, pr_id=33, head_sha=HEAD).update(attempts=MAX_DISPATCH_ATTEMPTS)

        assert self._arm() is None

        row = AutoReviewDispatch.objects.get(slug=SLUG, pr_id=33, head_sha=HEAD)
        assert row.state == AutoReviewDispatch.State.RESOLVED
        assert row not in AutoReviewDispatch.saturated()

    def test_a_hold_on_the_plan_alone_is_answered_by_an_amended_plan_so_no_review_is_armed(self) -> None:
        self._held(_PLAN_ONLY)

        assert self._arm() is None

    def test_a_hold_on_the_plan_and_on_code_is_armed_even_where_no_claim_exists(self) -> None:
        hold = ReviewVerdict.record(
            pr_id=33,
            slug=SLUG,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.HOLD,
            reviewer_identity=assigned_reviewer_identity(33),
            findings=[_PLAN_ONLY, _BLOCKING],
        )

        row = self._arm()

        assert row is not None
        assert row.task is not None
        assert f"ASSIGNED as `{assigned_reviewer_identity(33)}-answered-{hold.pk}`" in row.task.execution_reason

    def test_a_head_that_moved_starts_the_ordinary_lap(self) -> None:
        self._held()

        row = self._arm(head=NEW_HEAD)

        assert row is not None
        assert row.attempts == 1
        assert row.task is not None
        assert f"ASSIGNED as `{assigned_reviewer_identity(33)}`" in row.task.execution_reason
        assert AutoReviewDispatch.objects.get(slug=SLUG, pr_id=33, head_sha=HEAD).state == (
            AutoReviewDispatch.State.RESOLVED
        )


class TestHeldLockLeavesNoOrphanClaim:
    def test_a_lock_held_by_another_reviewer_arms_nothing_at_all(self) -> None:
        MRReviewLock.acquire(slug=SLUG, pr_id=33, holder="someone-else", mr_url=URL)

        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None
        assert AutoReviewDispatch.objects.count() == 0, (
            "a refused enqueue must leave no claim row behind — a half-claimed head would "
            "dedup the next tick out of arming a review that was never dispatched"
        )
        assert Task.objects.filter(phase=REVIEWING_PHASE).count() == 0


class TestUnverdictedHeadIsAlwaysReArmable:
    """The invariant, stated once and asserted end to end.

    A PR with no ``merge_safe`` verdict at its live head and no review still in
    flight is always re-armable. Several pull requests were each in exactly
    that state while the sweep declined to act, because the dispatch claim they
    had already spent was permanent.

    Liveness is read from the claim's DEADLINE and nowhere else — the same proxy
    ``MRReviewLock`` uses. A second liveness answer (the task's status) would
    deadlock on the zombie a crashed worker leaves in ``claimed``, which is the
    failure this fix exists to remove.
    """

    def test_the_head_re_arms_and_the_merge_lock_is_free_again(self) -> None:
        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert first is not None
        assert MRReviewLock.active_lock_for(slug=SLUG, pr_id=33) is not None

        # The reviewer dies: no verdict is ever recorded, and both claims expire.
        past = timezone.now() - dt.timedelta(minutes=1)
        AutoReviewDispatch.objects.filter(pk=first.pk).update(deadline=past)
        MRReviewLock.objects.filter(slug=SLUG, pr_id=33).update(deadline=past)

        assert ReviewVerdict.objects.filter(slug=SLUG, pr_id=33, reviewed_sha=HEAD).count() == 0
        assert MRReviewLock.active_lock_for(slug=SLUG, pr_id=33) is None, (
            "an expired lock must not read as a review in flight"
        )

        again = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")

        assert again is not None
        assert again.task is not None
        assert again.task.status == Task.Status.PENDING
        assert MRReviewLock.active_lock_for(slug=SLUG, pr_id=33) is not None

    def test_the_superseded_task_stops_counting_as_armed(self) -> None:
        # The claim carries exactly one task FK, so re-arming moves it to the new
        # task and the dead one falls out of `not_auto_review_armed()`. That is
        # what lets the loop's orphan reaper clear the zombie: it stays off
        # ARMED tasks, and after the re-arm this one is no longer armed.
        first = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert first is not None
        assert first.task is not None
        stale_task_pk = first.task.pk
        assert Task.objects.filter(pk=stale_task_pk).not_auto_review_armed().count() == 0

        past = timezone.now() - dt.timedelta(minutes=1)
        AutoReviewDispatch.objects.filter(pk=first.pk).update(deadline=past)
        MRReviewLock.objects.filter(slug=SLUG, pr_id=33).update(deadline=past)
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is not None

        assert Task.objects.filter(pk=stale_task_pk).not_auto_review_armed().count() == 1


class TestARefusedHeadIsTerminalButThePrIsNot:
    """The latch names a SPENT head's cause; it never shortens the retry.

    A refused ``merge_safe``-over-red-checks verdict leaves the head with no verdict, which
    is what :meth:`enqueue` re-arms on once the deadline lapses. Latching that on the FIRST
    refusal was wrong: the refusal compares two fields of one reviewer's envelope, so it
    describes the reviewer, and most heads that hit it recorded a verdict at the
    SAME head on a later attempt. The latch therefore fires only at
    :data:`MAX_DISPATCH_ATTEMPTS`, where the budget is spent anyway, and its whole value is
    that ``refused`` names a cause where ``saturated`` names only a count.
    """

    @staticmethod
    def _arm(head: str = HEAD) -> AutoReviewDispatch:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=head, pr_url=URL, overlay="teatree")
        assert row is not None
        return row

    @staticmethod
    def _expire() -> None:
        past = timezone.now() - dt.timedelta(minutes=1)
        AutoReviewDispatch.objects.filter(slug=SLUG, pr_id=33).update(deadline=past)
        MRReviewLock.objects.filter(slug=SLUG, pr_id=33).update(deadline=past)

    @classmethod
    def _exhaust(cls, head: str = HEAD) -> AutoReviewDispatch:
        """Drive the head's claim to its last attempt — the only state the latch acts on."""
        row = cls._arm(head)
        while row.attempts < MAX_DISPATCH_ATTEMPTS:
            cls._expire()
            row = cls._arm(head)
        assert row.attempts == MAX_DISPATCH_ATTEMPTS
        return row

    def test_the_unique_key_is_per_head_so_a_new_head_is_a_different_row(self) -> None:
        # The safety valve, read off the schema rather than inferred: nothing keyed on
        # (slug, pr_id) alone can be latched by a refusal at one head.
        key = next(
            constraint
            for constraint in AutoReviewDispatch._meta.constraints
            if constraint.name == "uniq_auto_review_slug_pr_head"
        )
        assert list(key.fields) == ["slug", "pr_id", "head_sha"]

    def test_a_refusal_below_the_bound_leaves_the_head_re_armable(self) -> None:
        """The correction, and the property the first-refusal latch destroyed.

        Two thirds of the heads that hit this refusal recovered on a later attempt, so a
        refusal with budget remaining must change nothing at all.
        """
        row = self._arm()
        assert row.attempts < MAX_DISPATCH_ATTEMPTS

        assert AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD) is False
        row.refresh_from_db()
        assert row.state == AutoReviewDispatch.State.DISPATCHED

        self._expire()
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is not None

    def test_a_refused_head_is_never_re_acquired_even_past_its_deadline(self) -> None:
        row = self._exhaust()
        assert AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD) is True
        row.refresh_from_db()
        assert row.state == AutoReviewDispatch.State.REFUSED

        self._expire()

        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL) is None

    def test_the_latch_moves_the_head_off_the_saturation_ledger_onto_a_named_cause(self) -> None:
        """The surface swap, asserted in both directions so it can never happen silently.

        A spent claim is reported by ``t3 doctor check`` as saturated — "three attempts ran
        out", which is also what three crashed reviewers look like. The latch is what tells
        those apart, and it takes the row off that ledger when it does.
        """
        self._exhaust()
        self._expire()
        assert AutoReviewDispatch.saturated().count() == 1

        AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD)

        assert AutoReviewDispatch.saturated().count() == 0

    def test_a_new_head_on_a_refused_pr_arms_normally(self) -> None:
        self._exhaust()
        AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD)
        self._expire()  # the per-MR lock is released by its own TTL, never by the refusal

        rearmed = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=NEW_HEAD, pr_url=URL, overlay="teatree")

        assert rearmed is not None
        assert rearmed.state == AutoReviewDispatch.State.DISPATCHED

    def test_refusing_frees_no_per_mr_lock(self) -> None:
        """The lock outlives the refusal.

        Releasing here freed a lock this refusal cannot prove it owns: the lock is per
        ``(slug, pr_id)`` while the claim is per head, so a late refusal at a spent head
        could release the lock a LIVE review at a newer head is holding.
        A refusal records nothing a merge can consume, so it has nothing to unblock; the
        lock's own ``deadline`` and ``reconcile_stale`` free it, as they did before.
        """
        self._exhaust()
        assert MRReviewLock.objects.get(slug=SLUG, pr_id=33).state == MRReviewLock.State.REVIEW_DISPATCHED

        assert AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD) is True

        assert MRReviewLock.objects.get(slug=SLUG, pr_id=33).state == MRReviewLock.State.REVIEW_DISPATCHED

    def test_refusing_an_unclaimed_head_is_a_no_op_and_touches_no_lock(self) -> None:
        self._exhaust()

        assert AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=NEW_HEAD) is False
        assert MRReviewLock.objects.get(slug=SLUG, pr_id=33).state == MRReviewLock.State.REVIEW_DISPATCHED

    def test_a_resolved_claim_is_not_downgraded_to_refused(self) -> None:
        # A verdict already covers this tree; a later refusal must not erase that record.
        row = self._exhaust()
        AutoReviewDispatch.mark_resolved(slug=SLUG, pr_id=33, head_sha=HEAD)

        assert AutoReviewDispatch.mark_refused(slug=SLUG, pr_id=33, head_sha=HEAD) is False
        row.refresh_from_db()
        assert row.state == AutoReviewDispatch.State.RESOLVED

    def test_a_later_verdict_retires_an_unverified_claim(self) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=33, head_sha=HEAD, pr_url=URL, overlay="teatree")
        assert row is not None
        assert AutoReviewDispatch.mark_unverified(slug=SLUG, pr_id=33, head_sha=HEAD) is True

        assert AutoReviewDispatch.mark_resolved(slug=SLUG, pr_id=33, head_sha=HEAD) is True
        row.refresh_from_db()
        assert row.state == AutoReviewDispatch.State.RESOLVED

"""``t3 <overlay> review record`` / ``review status`` + the ``ticket clear`` record seam.

Integration-style: the real guarded factory (``ReviewVerdict.record`` via the
``review record`` management command), the real ``ticket clear`` issuance seam,
real ORM rows. Only the forge head/checks lookups — the unstoppable external
``glab`` calls — are stubbed, so the suite never touches the network.

The payoff under test: record a verdict, move the PR head, and ``review
status`` reports *stale* (re-review needed); record at the live head with green
checks and it reports *safe-to-approve*; with nothing recorded it reports *no
verdict*. Issuing a CLEAR records a merge_safe verdict as a by-product so the
two contracts stay coherent.

``TestUnreadableForgeIsNotAVerdict`` covers the fourth case: the forge could not
be read at all. Neither half of that — no head, no rollup — is a fact about the
pull request, so neither may be reported as *stale* or as *checks failed*; both
would send a reader off to spend a cold re-review on a tree nobody touched. Those
tests drive the REAL classifier over a stubbed GitLab client, not a patched verdict
constant, so a producer that went back to saying "failed" fails them.
"""

import os
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from io import StringIO
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.diff_scope import ChangedFileSet
from teatree.core.modelkit.forge_readability import HEAD_SHA_UNREADABLE, LiveChecksRead, LiveHeadRead
from teatree.core.models import MergeClear, ReviewVerdict, Ticket
from teatree.core.publishing.forge_head import ForgeHead
from teatree.core.review.review_flow import ReviewState
from teatree.core.review.review_flow_state import review_decision
from teatree.core.review.verdict_findings import FindingsRenderError
from tests._forge_heads import forge_head
from tests._gitlab_merge_stub import FailingGitLabClient, GitLabApiStub, PipelinesGitLabClient, patch_gitlab
from tests.factories import TicketFactory

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_REVIEWED = "a" * 40
_MOVED = "b" * 40
_URL = "https://gitlab.com/souliane/teatree/-/merge_requests/1680"
_HEAD_READ = "teatree.core.merge.ci_rollup.CodeHostQuery.live_head_read"


def _record(**overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "reviewed_sha": _REVIEWED,
        "verdict": "merge_safe",
        "reviewer_identity": "cold-reviewer",
        "gh_verify_result": "green",
        "blast_class": "logic",
    }
    kwargs.update(overrides)
    return cast(
        "dict[str, object]",
        call_command("review", "record", "1680", "souliane/teatree", **kwargs),
    )


def _refused_record(**overrides: object) -> str:
    """The stderr of a refused ``review record``, asserting the nonzero exit."""
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        _record(stderr=err, **overrides)
    assert exc.value.code == 1
    return err.getvalue()


def _status(*, head: str, checks: str = "green") -> dict[str, object]:
    # The head seam is the READ, not the sha: an unreadable forge and a forge
    # reporting no head are different facts, and only the read carries both.
    with (
        patch(_HEAD_READ, return_value=LiveHeadRead.of(head)),
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value=checks),
    ):
        return cast("dict[str, object]", call_command("review", "status", _URL))


def _status_text(*, head: str, checks: str = "green") -> str:
    """The HUMAN line ``review status`` prints — what an operator actually reads."""
    err = StringIO()
    with (
        patch(_HEAD_READ, return_value=LiveHeadRead.of(head)),
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value=checks),
    ):
        call_command("review", "status", _URL, stderr=err)
    return err.getvalue()


def _failed_pipeline() -> list[dict[str, object]]:
    return [{"id": 1, "status": "failed", "sha": _REVIEWED, "source": "push"}]


def _status_over_live_checks(*, head: str, client: GitLabApiStub) -> dict[str, object]:
    with patch(_HEAD_READ, return_value=LiveHeadRead.of(head)), patch_gitlab(client):
        return cast("dict[str, object]", call_command("review", "status", _URL))


@contextmanager
def _no_ambient_forge_tokens() -> Generator[None]:
    with patch.dict("os.environ"):
        for name in ("GITLAB_TOKEN",):
            os.environ.pop(name, None)
        yield


def _status_over_forge_stub(*, head: str) -> tuple[dict[str, object], str]:
    """``review status`` with the head AND the rollup read through the scripted GitLab transport."""
    err = StringIO()
    with _no_ambient_forge_tokens(), patch_gitlab(GitLabApiStub(sha=head)):
        result = cast("dict[str, object]", call_command("review", "status", _URL, stderr=err))
    return result, err.getvalue()


class TestRecordCommand(TestCase):
    def test_pass_beside_standing_hold_emits_hold_reaction(self) -> None:
        review = int(TicketFactory(role=Ticket.Role.REVIEWER, issue_url=_URL).pk)
        _record(verdict="hold", reviewer_identity="cold-reviewer-a", ticket_id=review)
        with (
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=object()),
            patch("teatree.loop.review_claim.emit_review_done_reactions", return_value=["eyes"]) as emit,
        ):
            _record(reviewer_identity="cold-reviewer-b", ticket_id=review)
        forge_head(_URL, ForgeHead(_REVIEWED, approved_at_head=False, threads=()))

        emit.assert_called_once()
        assert review_decision(_URL).state is ReviewState.CHECKS_PENDING

    def test_record_persists_a_verdict_with_findings(self) -> None:
        findings = '[{"severity": "nit", "summary": "rename x", "file": "a.py", "line": 9}]'
        result = _record(findings_json=findings)
        assert result["recorded"]
        assert result["findings_count"] == 1
        stored = ReviewVerdict.objects.get(pk=result["verdict_id"])
        assert stored.structured_findings[0].location() == "a.py:9"

    def test_record_without_reviewed_sha_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            call_command("review", "record", "1680", "souliane/teatree", reviewer_identity="r")

    def test_record_merge_safe_on_red_checks_is_refused(self) -> None:
        # FIX-EXPEDITE: a merge_safe verdict can never carry a FAILED result (even expedited).
        # The CLI path reads CI live too, so the refusal names what the forge said.
        with patch(
            "teatree.core.management.commands._review_impl.live_checks_at",
            return_value=LiveChecksRead(status="failed", detail="failing workflow run(s): test (3.13)"),
        ):
            refusal = _refused_record(gh_verify_result="failed")

        assert "never carry gh_verify_result=failed" in refusal
        assert "CONFIRMS red" in refusal
        assert ReviewVerdict.objects.count() == 0

    def test_record_invalid_findings_json_is_refused(self) -> None:
        assert _refused_record(findings_json="{not json")
        assert ReviewVerdict.objects.count() == 0

    def test_record_non_array_findings_json_is_refused(self) -> None:
        assert "array" in _refused_record(findings_json='{"severity": "nit"}').lower()
        assert ReviewVerdict.objects.count() == 0

    def test_record_with_unknown_ticket_id_is_refused(self) -> None:
        assert "not found" in _refused_record(ticket_id=999999).lower()
        assert ReviewVerdict.objects.count() == 0


class TestStatusCommand(TestCase):
    def test_no_recorded_verdict_path(self) -> None:
        result = _status(head=_REVIEWED)
        assert result["state"] == "no_verdict"
        assert ReviewVerdict.objects.count() == 0

    def test_safe_to_approve_when_recorded_at_live_head_and_checks_green(self) -> None:
        _record()
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"
        assert result["reviewed_sha"] == _REVIEWED
        assert result["current_head_sha"] == _REVIEWED

    def test_stale_when_head_moved_off_reviewed_sha(self) -> None:
        _record()
        result = _status(head=_MOVED)
        assert result["state"] == "stale"
        assert result["reviewed_sha"] == _REVIEWED
        assert result["current_head_sha"] == _MOVED

    def test_not_safe_when_checks_not_green_at_head(self) -> None:
        _record()
        result = _status(head=_REVIEWED, checks="failed")
        assert result["state"] == "not_safe"

    def test_hold_verdict_at_head_reports_not_safe(self) -> None:
        _record(verdict="hold", gh_verify_result="failed")
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "not_safe"
        assert result["verdict"] == ReviewVerdict.Verdict.HOLD

    def test_unverified_verdict_names_the_evidence_gap(self) -> None:
        ReviewVerdict.record(
            pr_id=1680,
            slug="souliane/teatree",
            reviewed_sha=_REVIEWED,
            verdict="unverified",
            reviewer_identity="cold-reviewer",
            evidence_gaps=["ci_unreadable"],
        )

        assert "ci_unreadable" in _status_text(head=_REVIEWED)

    def test_status_reports_latest_verdict_after_re_review_at_moved_head(self) -> None:
        _record()
        _record(reviewed_sha=_MOVED)
        result = _status(head=_MOVED)
        assert result["state"] == "safe_to_approve"
        assert result["reviewed_sha"] == _MOVED

    def test_unparseable_url_is_refused(self) -> None:
        with pytest.raises(SystemExit):
            call_command("review", "status", "not-a-pr-url")


@pytest.mark.usefixtures("readable_ship_tree")
class TestTicketClearRecordsVerdict(TestCase):
    def test_issuing_a_clear_records_a_merge_safe_verdict_sibling(self) -> None:
        ticket = TicketFactory()
        with patch_gitlab(GitLabApiStub(sha=_REVIEWED)):
            result = cast(
                "dict[str, object]",
                call_command(
                    "ticket",
                    "clear",
                    "1680",
                    "souliane/teatree",
                    reviewed_sha=_REVIEWED,
                    reviewer_identity="cold-reviewer",
                    blast_class="docs",
                    forge="gitlab",
                    ticket_id=int(ticket.pk),
                ),
            )
        assert result["issued"]
        verdict = ReviewVerdict.objects.get(pk=result["recorded_verdict_id"])
        assert verdict.is_merge_safe()
        assert verdict.reviewed_sha == _REVIEWED
        assert verdict.blast_class == MergeClear.BlastClass.DOCS
        assert verdict.ticket_id == ticket.pk

    def test_cleared_pr_is_then_safe_to_approve_via_status(self) -> None:
        ticket = TicketFactory()
        with patch_gitlab(GitLabApiStub(sha=_REVIEWED)):
            call_command(
                "ticket",
                "clear",
                "1680",
                "souliane/teatree",
                reviewed_sha=_REVIEWED,
                reviewer_identity="cold-reviewer",
                forge="gitlab",
                ticket_id=int(ticket.pk),
            )
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"


class TestRecordDiffScopeGate(TestCase):
    """``review record`` reads the PR's changed-file set and refuses a branch-only probe."""

    _SRC_FINDING = (
        '[{"severity": "high", "summary": "grant is too narrow", '
        '"file": "src/teatree/core/modelkit/phase_tools.py", "line": 41}]'
    )

    def _record_src_finding(self, changed: ChangedFileSet, **overrides: object) -> dict[str, object]:
        with patch(
            "teatree.core.management.commands._review_impl.changed_file_set_for_findings",
            return_value=changed,
        ):
            return _record(verdict="hold", findings_json=self._SRC_FINDING, **overrides)

    def _refused_src_finding(self, changed: ChangedFileSet, **overrides: object) -> str:
        err = StringIO()
        with pytest.raises(SystemExit) as exc:
            self._record_src_finding(changed, stderr=err, **overrides)
        assert exc.value.code == 1
        return err.getvalue()

    def test_a_blocking_finding_outside_the_changed_set_is_refused(self) -> None:
        refusal = self._refused_src_finding(ChangedFileSet.known(["skills/review/SKILL.md"]))

        assert "t3 review merge-tree" in refusal
        assert ReviewVerdict.objects.count() == 0

    def test_the_merge_result_retake_flag_records_the_same_finding(self) -> None:
        result = self._record_src_finding(ChangedFileSet.known(["skills/review/SKILL.md"]), merge_result_retake=True)

        assert result["recorded"]
        assert ReviewVerdict.objects.count() == 1

    def test_a_verdict_with_no_blocking_citation_never_reads_the_diff(self) -> None:
        with patch("teatree.core.review.diff_scope_probe.changed_file_set_for") as fetch:
            result = _record(findings_json='[{"severity": "nit", "summary": "rename x", "file": "a.py"}]')

        fetch.assert_not_called()
        assert result["recorded"]


class TestUnreadableForgeIsNotAVerdict(TestCase):
    """A forge nobody could read says nothing about the PR — and must not pretend to."""

    def test_an_unreadable_head_is_not_reported_as_stale(self) -> None:
        """A merge_safe PR, untouched, is not stale because the forge answered 503.

        ``is_stale_at("")`` is ``reviewed_sha != ""`` — always true — so every head
        read the forge failed to answer arrived at the reader as head drift, and each
        one cost a full cold re-review of a tree that had not moved.
        """
        _record()
        result = _status(head=HEAD_SHA_UNREADABLE)
        assert result["state"] == "head_unreadable"
        assert result["verdict"] == ReviewVerdict.Verdict.MERGE_SAFE

    def test_a_forge_that_names_no_head_is_also_not_reported_as_stale(self) -> None:
        # A readable-but-degraded payload carrying no oid is the same non-answer: a
        # real PR always has a head, so "" is a failed read, not a moved branch.
        _record()
        assert _status(head="")["state"] == "head_unreadable"

    def test_an_unreadable_rollup_is_not_reported_as_failing_checks(self) -> None:
        """The rollup query itself 503s: no verdict exists, so none may be reported."""
        _record()
        result = _status_over_live_checks(head=_REVIEWED, client=FailingGitLabClient())
        assert result["state"] == "checks_unreadable"
        assert result["verdict"] == ReviewVerdict.Verdict.MERGE_SAFE

    def test_a_genuinely_failing_required_check_still_reports_failed(self) -> None:
        """The over-correction guard: a real red must NOT be laundered into "unreadable".

        "Stop saying failed" is otherwise satisfiable by never saying it, which would
        report a genuinely red PR as a forge hiccup worth retrying.
        """
        _record()
        result = _status_over_live_checks(head=_REVIEWED, client=PipelinesGitLabClient(_failed_pipeline()))
        assert result["state"] == "not_safe"
        assert result["live_checks"] == "failed"

    def test_a_recorded_verdict_survives_an_unreadable_head_unchanged(self) -> None:
        # The whole payoff: the row is untouched, so the retry that follows the hiccup
        # answers safe-to-approve from the SAME verdict rather than from a new review.
        _record()
        _status(head=HEAD_SHA_UNREADABLE)
        assert _status(head=_REVIEWED, checks="green")["state"] == "safe_to_approve"
        assert ReviewVerdict.objects.count() == 1


class TestAnUnreadableReadNeverClaimsTheVerdictStands(TestCase):
    """An unreadable head or rollup leaves the recorded verdict UNVERIFIED, so no line may say it stands."""

    def _assert_cannot_verify(self, text: str, *, lead: str) -> None:
        assert text.strip().startswith(lead), text
        assert "cannot verify" in text, text
        assert "may be stale" in text, text
        assert "why:" in text, text
        assert "stands" not in text.lower(), text

    def test_an_unreadable_head_says_it_cannot_verify_instead_of_claiming_the_verdict_stands(self) -> None:
        _record()
        with _no_ambient_forge_tokens():
            text = _status_text(head=HEAD_SHA_UNREADABLE)

        self._assert_cannot_verify(text, lead="head unreadable")

    def test_status_help_does_not_claim_an_unreadable_verdict_stands(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "teatree", "review", "status", "--help"],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.django_settings"},
        )
        help_text = " ".join(result.stdout.split())
        assert result.returncode == 0, result.stderr
        assert "cannot verify" in help_text
        assert "recorded verdict stands" not in help_text

    def test_an_unreadable_rollup_says_it_cannot_verify_instead_of_claiming_the_verdict_stands(self) -> None:
        _record()
        err = StringIO()
        with (
            _no_ambient_forge_tokens(),
            patch(_HEAD_READ, return_value=LiveHeadRead.of(_REVIEWED)),
            patch_gitlab(FailingGitLabClient()),
        ):
            call_command("review", "status", _URL, stderr=err)

        self._assert_cannot_verify(err.getvalue(), lead="checks unreadable")

    def test_a_readable_forge_with_no_ambient_token_reports_safe_to_approve(self) -> None:
        _record()
        result, text = _status_over_forge_stub(head=_REVIEWED)

        assert result["state"] == "safe_to_approve", text
        assert result["current_head_sha"] == _REVIEWED


class TestStatusDegradesOnUnrenderableFindings(TestCase):
    """`review status` answers; `review findings` still refuses.

    Whether a finding RENDERS is unrelated to whether the head is SAFE TO APPROVE, so an
    unrenderable display row must not turn a read-only gate into a blocked decision. Both
    rows below were reproduced live during a cold review; they are written past the guarded
    factory because that is how legacy rows reached the column.
    """

    def _record_findings(self, findings: object) -> None:
        _record()
        ReviewVerdict.objects.filter(reviewed_sha=_REVIEWED).update(findings=findings)

    def test_status_returns_its_verdict_when_a_findings_row_is_a_non_dict(self) -> None:
        self._record_findings([{"severity": "nit", "summary": "ok"}, "just a string"])
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"
        assert result["findings"] == []
        assert result["findings_count"] == 2
        assert "finding 1 is str" in cast("str", result["findings_error"])

    def test_status_returns_its_verdict_when_a_findings_row_has_an_empty_summary(self) -> None:
        self._record_findings([{"severity": "blocker", "summary": "   ", "file": "a.py", "line": 1}])
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"
        assert result["findings_count"] == 1
        assert "empty summary" in cast("str", result["findings_error"])

    def test_status_returns_its_verdict_when_findings_is_not_a_list(self) -> None:
        self._record_findings({"severity": "nit", "summary": "x"})
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"
        assert result["findings_count"] == 0
        assert result["findings_error"]

    def test_a_hold_over_unrenderable_findings_still_reports_not_safe(self) -> None:
        _record(verdict="hold", gh_verify_result="failed")
        ReviewVerdict.objects.filter(reviewed_sha=_REVIEWED).update(findings=["just a string"])
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "not_safe"
        assert result["verdict"] == ReviewVerdict.Verdict.HOLD

    def test_a_well_formed_findings_row_is_unchanged(self) -> None:
        _record(findings_json='[{"severity": "nit", "summary": "rename x", "file": "a.py", "line": 9}]')
        result = _status(head=_REVIEWED, checks="green")
        assert result["state"] == "safe_to_approve"
        assert result["findings_count"] == 1
        assert cast("list[dict[str, object]]", result["findings"])[0]["summary"] == "rename x"
        assert "findings_error" not in result

    def _assert_findings_refuses(self, findings: object, expected: str) -> None:
        self._record_findings(findings)
        with pytest.raises(FindingsRenderError) as exc:
            call_command("review", "findings", _URL)
        assert expected in str(exc.value)

    def test_review_findings_still_raises_on_a_non_dict_row(self) -> None:
        self._assert_findings_refuses([{"severity": "nit", "summary": "ok"}, "just a string"], "finding 1 is str")

    def test_review_findings_still_raises_on_an_empty_summary_row(self) -> None:
        self._assert_findings_refuses(
            [{"severity": "blocker", "summary": "  ", "file": "a.py", "line": 1}], "empty summary"
        )


class TestAnUnreadableHeadNamesTheMissingCredential(TestCase):
    """§3: "the forge named no head" describes the symptom and hides the cause.

    Diagnosing it took a differential test across three pull requests, because the
    message said nothing about the venue carrying no forge credential — the one
    fact that would have made it immediately actionable.
    """

    def test_an_unreadable_head_names_the_credentials_the_read_authenticates_from(self) -> None:
        _record()
        with patch.dict("os.environ", {"GITLAB_TOKEN": ""}, clear=False):
            text = _status_text(head=HEAD_SHA_UNREADABLE)
        assert "GITLAB_TOKEN" in text, text
        assert "gitlab_token_pass_key" in text, text

    def test_a_present_ambient_credential_rules_out_a_missing_one_as_the_cause(self) -> None:
        _record()
        with patch.dict("os.environ", {"GITLAB_TOKEN": "a-real-token"}, clear=False):
            text = _status_text(head=HEAD_SHA_UNREADABLE)
        assert "an ambient credential IS present" in text, text
        assert "a-real-token" not in text, text

    def test_a_genuinely_moved_head_still_reports_stale_without_the_advisory(self) -> None:
        """The fix must not blur the two cases — only one of them is worth retrying."""
        _record()
        text = _status_text(head="f" * 40)
        assert "stale" in text, text
        assert "GITLAB_TOKEN" not in text, text

"""``lifecycle record-e2e-run`` records SHA-bound, POSTED E2E evidence.

Records an ``E2eMandatoryRun`` for the ticket at the reviewed head SHA. A green
run satisfies the mandatory-E2E gate only when ``--posted-url`` is given — a
recorded-but-unposted run records provenance but does NOT satisfy the gate
(user directive: recorded evidence is not enough, it must be posted).
"""

from io import StringIO
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.models import E2eMandatoryRun, PullRequest, Ticket, Worktree
from teatree.core.models.e2e_lane_receipt import E2eLaneReceipt
from tests._evidence_note_forge import BOT, EvidenceNote, NoteForge, note_forge

_SHA = "5" * 40
_NOTE_CHECK = "teatree.core.management.commands._test_plan.evidence_note_check"
_ISSUE = "https://example.com/issues/50"
_URL = f"{_ISSUE}#note_3"


def _our_note_at_the_recorded_head() -> NoteForge:
    return NoteForge(issue_notes=[EvidenceNote(3, head_sha=_SHA, marker=_ISSUE).raw()])


pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


class TestRecordE2ERunCommand(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree")

    def _run(self, *flags: str, forge: NoteForge | None = None) -> dict[str, object]:
        with note_forge(forge or _our_note_at_the_recorded_head()):
            return cast(
                "dict[str, object]",
                call_command("lifecycle", "record-e2e-run", str(self.ticket.pk), *flags),
            )

    def test_records_green_posted_run_satisfying_gate(self) -> None:
        result = self._run(
            "--spec",
            "e2e/widget.spec.ts",
            "--result",
            "green",
            "--head-sha",
            _SHA,
            "--posted-url",
            _URL,
            "--target",
            "stack",
        )
        assert result["recorded"] is True
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True
        assert E2eMandatoryRun.objects.get(ticket=self.ticket, head_sha=_SHA).target == "stack"
        assert result["target"] == "stack"

    def test_records_the_tenant_the_run_executed_as(self) -> None:
        flags = ("--spec", "e2e/widget.spec.ts", "--head-sha", _SHA, "--posted-url", _URL, "--target", "dev")

        result = self._run(*flags, "--tenant", "Tenanta")
        self._run(*flags, "--tenant", "tenanta", "--result", "red")

        row = E2eMandatoryRun.objects.get(ticket=self.ticket, head_sha=_SHA)
        assert (row.tenant, row.target, row.result) == ("tenanta", "dev", "red")
        assert result["tenant"] == "tenanta"

    def test_a_red_run_naming_no_tenant_or_target_refuses_a_later_green_of_any_leg(self) -> None:
        flags = ("--spec", "e2e/widget.spec.ts", "--head-sha", _SHA, "--posted-url", _URL)
        self._run(*flags, "--result", "red")

        with pytest.raises(SystemExit) as exit_info:
            self._run(*flags, "--tenant", "tenanta", "--target", "dev")

        assert exit_info.value.code == 1
        assert [run.result for run in E2eMandatoryRun.objects.filter(ticket=self.ticket)] == ["red"]
        leg = SpecLeg("e2e/widget.spec.ts", "tenanta", frozenset({"dev"}))
        assert not E2eMandatoryRun.has_green_evidence(self.ticket, _SHA, legs=[leg])

    def test_a_run_given_no_flags_takes_the_tenant_and_target_its_note_states(self) -> None:
        note = EvidenceNote(3, head_sha=_SHA, marker=_ISSUE, stated="Tenant: tenanta\nTarget: dev").raw()
        flags = ("--spec", "e2e/widget.spec.ts", "--head-sha", _SHA, "--posted-url", _URL)

        result = self._run(*flags, forge=NoteForge(issue_notes=[note]))

        row = E2eMandatoryRun.objects.get(ticket=self.ticket, head_sha=_SHA)
        assert (row.tenant, row.target) == ("tenanta", "dev")
        assert (result["tenant"], result["target"]) == ("tenanta", "dev")

    def test_a_note_without_a_receipt_cannot_record_a_named_lane(self) -> None:
        spec = "e2e/widget.spec.ts"
        note = EvidenceNote(
            3, head_sha=_SHA, marker=_ISSUE, stated=f"Specs: `{spec}`\nResult: **green**\nLane: checkout\nTarget: qa"
        ).raw()
        forge = NoteForge(issue_notes=[note])
        flags = ("--head-sha", _SHA, "--posted-url", _URL)
        with pytest.raises(SystemExit):
            self._run("--spec", "e2e/other.spec.ts", *flags, forge=forge)

        with pytest.raises(SystemExit):
            self._run("--spec", spec, *flags, forge=forge)
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_a_partial_lane_run_cannot_be_recorded_as_green(self) -> None:
        self._assert_runner_receipt_cannot_be_recorded_as_green("partial")

    def test_a_read_back_runner_failure_cannot_be_recorded_as_green(self) -> None:
        self._assert_runner_receipt_cannot_be_recorded_as_green("red")

    def _assert_runner_receipt_cannot_be_recorded_as_green(self, result: str) -> None:
        spec = "e2e/widget.spec.ts"
        repo = "example/shop"
        request = f"https://gitlab.com/{repo}/-/merge_requests/3"
        posted = f"{request}#note_3"
        PullRequest.objects.create(ticket=self.ticket, overlay=self.ticket.overlay, url=request, repo=repo, iid="3")
        receipt = E2eLaneReceipt.objects.create(
            host="gitlab.com",
            repo=repo,
            head_sha=_SHA,
            spec=spec,
            lane="checkout",
            target="qa",
            result=result,
            posted_url=posted,
        )
        note = EvidenceNote(3, head_sha=_SHA, marker=receipt.note_key).raw()
        output = StringIO()
        flags = ("--spec", spec, "--head-sha", _SHA, "--posted-url", posted)
        with note_forge(NoteForge(pr_notes=[note])), pytest.raises(SystemExit):
            call_command("lifecycle", "record-e2e-run", str(self.ticket.pk), *flags, stderr=output)

        assert f"The linked receipt does not record {spec!r} as 'green' in lane 'checkout'." in output.getvalue()
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_a_flag_that_contradicts_the_tenant_its_note_states_is_refused(self) -> None:
        note = EvidenceNote(3, head_sha=_SHA, marker=_ISSUE, stated="Tenant: tenantd\nTarget: dev").raw()
        flags = ("--spec", "e2e/widget.spec.ts", "--head-sha", _SHA, "--posted-url", _URL, "--tenant", "tenanta")

        with pytest.raises(SystemExit) as exit_info:
            self._run(*flags, forge=NoteForge(issue_notes=[note]))

        assert exit_info.value.code == 1
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_green_run_without_posted_url_does_not_satisfy_gate(self) -> None:
        result = self._run("--spec", "e2e/widget.spec.ts", "--result", "green", "--head-sha", _SHA)
        assert result["recorded"] is True
        # Recorded, but unposted -> gate not satisfied.
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_records_red_run_without_satisfying_gate(self) -> None:
        self._run("--spec", "e2e/widget.spec.ts", "--result", "red", "--head-sha", _SHA, "--posted-url", _URL)
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is False

    def test_refuses_missing_spec(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            self._run("--spec", "", "--result", "green", "--head-sha", _SHA, "--posted-url", _URL)
        assert exc_info.value.code == 1

    def test_refuses_a_spec_that_names_no_single_spec_file(self) -> None:
        for spec in ("e2e/", "e2e/playwright/**/*.spec.ts", "all specs", "e2e/playwright/web"):
            with self.subTest(spec=spec), pytest.raises(SystemExit) as exc_info:
                self._run("--spec", spec, "--result", "green", "--head-sha", _SHA, "--posted-url", _URL)
            assert exc_info.value.code == 1
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()

    def test_refuses_bad_sha(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            self._run("--spec", "x", "--result", "green", "--head-sha", "abc", "--posted-url", _URL)
        assert exc_info.value.code == 1


_PRODUCT = "example-group/example-product"
_MR = f"https://gitlab.com/{_PRODUCT}/-/merge_requests/8"
_SHOT_ONE = f"/uploads/{'1' * 32}/warning-list.png"
_SHOT_TWO = f"/uploads/{'2' * 32}/archive.jpg"
_SHOT_GONE = f"/uploads/{'3' * 32}/missing.png"


class TestTheScreenshotsTheNoteEmbeds(TestCase):
    """A change that shows in the application counts the pictures embedded in our note that resolve on the forge."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree")
        PullRequest.objects.create(ticket=self.ticket, url=_MR, repo=_PRODUCT, iid="8")
        self.stderr = StringIO()

    def _record(self, forge: NoteForge) -> dict[str, object]:
        with note_forge(forge), patch(f"{_NOTE_CHECK}.diff_display_impacting", return_value=True):
            return cast(
                "dict[str, object]",
                call_command(
                    "lifecycle",
                    "record-e2e-run",
                    str(self.ticket.pk),
                    "--spec",
                    "e2e/warning-list.spec.ts",
                    "--head-sha",
                    _SHA,
                    "--posted-url",
                    f"{_MR}#note_9",
                    stderr=self.stderr,
                ),
            )

    def _refused(self, forge: NoteForge) -> str:
        with pytest.raises(SystemExit) as exit_info:
            self._record(forge)
        assert exit_info.value.code == 1
        assert not E2eMandatoryRun.objects.filter(ticket=self.ticket).exists()
        return self.stderr.getvalue()

    def test_pictures_uploaded_into_our_note_by_hand_are_the_runs_screenshots(self) -> None:
        note = EvidenceNote(9, head_sha=_SHA, marker=_MR, pictures=(_SHOT_ONE, _SHOT_TWO, _SHOT_GONE)).raw()
        forge = NoteForge(pr_notes=[note], uploads={_SHOT_ONE, _SHOT_TWO})

        result = self._record(forge)

        assert result["screenshots"] == [_SHOT_ONE, _SHOT_TWO]
        assert E2eMandatoryRun.has_green_evidence(self.ticket, _SHA) is True
        assert forge.verified == [(_PRODUCT, _SHOT_ONE), (_PRODUCT, _SHOT_TWO), (_PRODUCT, _SHOT_GONE)]

    def test_pictures_that_do_not_resolve_on_the_forge_are_no_screenshot(self) -> None:
        note = EvidenceNote(9, head_sha=_SHA, marker=_MR, pictures=(_SHOT_GONE,)).raw()

        refusal = self._refused(NoteForge(pr_notes=[note]))

        assert "embeds no screenshot" in refusal
        assert "missing.png (upload fetch returned HTTP 404)" in refusal

    def test_pictures_that_resolve_count_only_in_our_own_note_for_the_recorded_head(self) -> None:
        def forge(*, author: str = BOT, head_sha: str = _SHA) -> NoteForge:
            note = EvidenceNote(9, head_sha=head_sha, marker=_MR, author=author, pictures=(_SHOT_ONE,)).raw()
            return NoteForge(pr_notes=[note], uploads={_SHOT_ONE})

        colleague, stale, ours = forge(author="colleague"), forge(head_sha="6" * 40), forge()

        assert "not posted by one of our identities" in self._refused(colleague)
        assert "Post the evidence for the pushed head first" in self._refused(stale)
        assert self._record(ours)["screenshots"] == [_SHOT_ONE]
        assert (colleague.verified, stale.verified) == ([], [])

    def test_a_picture_the_forge_cannot_read_refuses_the_run_as_unreadable(self) -> None:
        note = EvidenceNote(9, head_sha=_SHA, marker=_MR, pictures=(_SHOT_ONE,)).raw()
        forge = NoteForge(pr_notes=[note], uploads={_SHOT_ONE}, upload_error=ConnectionError("forge down"))

        refusal = self._refused(forge)

        assert "pictures of the linked note cannot be read: forge down" in refusal


class TestRecordE2ERunStampsWorktree(TestCase):
    """Recording an E2E run stamps ``last_e2e_run`` on the running worktree.

    The idle-stack reaper reads ``last_e2e_run`` to KEEP the live target of
    in-flight evidence work, so the stamp is what prevents the reaper from
    tearing down a stack an E2E run just touched.
    """

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree")

    def _worktree(self, *, state: Worktree.State) -> Worktree:
        return Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="backend",
            branch="60-feat",
            state=state,
        )

    def _run(self) -> None:
        with note_forge(_our_note_at_the_recorded_head()):
            call_command(
                "lifecycle",
                "record-e2e-run",
                str(self.ticket.pk),
                "--spec",
                "e2e/widget.spec.ts",
                "--result",
                "green",
                "--head-sha",
                _SHA,
                "--posted-url",
                _URL,
            )

    def test_running_worktree_is_stamped(self) -> None:
        wt = self._worktree(state=Worktree.State.SERVICES_UP)
        assert wt.last_e2e_run is None
        self._run()
        wt.refresh_from_db()
        assert wt.last_e2e_run is not None

    def test_ready_worktree_is_stamped(self) -> None:
        wt = self._worktree(state=Worktree.State.READY)
        self._run()
        wt.refresh_from_db()
        assert wt.last_e2e_run is not None

    def test_dormant_worktree_is_not_stamped(self) -> None:
        wt = self._worktree(state=Worktree.State.PROVISIONED)
        self._run()
        wt.refresh_from_db()
        assert wt.last_e2e_run is None

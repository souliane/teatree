"""A recorded verdict's findings are readable through the CLI and reach the PR.

Before this, ``review status`` reported ``findings_count: 4`` and no surface
rendered the four: the author could not fix what they could not read, and a
later reviewer could not check the findings were addressed. These tests pin the
three halves of the fix — the read (``review findings`` / ``status --json``),
the publish (automatic on record, retryable through ``publish-findings``), and
the loud refusal that replaced the silent drop.
"""

import json
from io import StringIO
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.backend_protocols import CodeHostBackend, PrOpenState, PrReview
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import CriticDispatch, Finding, PullRequest, ReviewVerdict, Session, Task, Ticket
from teatree.core.review.code_review_wording import CODE_REVIEW
from teatree.core.review.verdict_findings import marker_for
from teatree.hooks import _repo_visibility
from teatree.types import RawAPIDict
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import OwnerNamedCase, register_owner_aliases
from tests._publication_forge import publishing_to
from tests._send_gate import allow_forge_repos
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SHA = "a" * 40
_SLUG = "example-owner/widgets"
_URL = "https://gitlab.com/example-owner/widgets/-/merge_requests/76"
_OWNED_ON_GITLAB = {"gitlab.com": ["example-owner"]}
_FINDINGS = json.dumps(
    [
        {"severity": "blocker", "summary": "unbounded loop", "file": "a.py", "line": 9},
        {"severity": "nit", "kind": "nit", "summary": "rename x", "file": "b.py", "line": 0},
    ]
)


_CHANGED = ("a.py", "b.py", "c.py")
_ADDED_LINES = "@@ -0,0 +1,40 @@\n" + "".join(f"+line {number}\n" for number in range(1, 41))


class _FakeHost:
    """A PR whose live head is the reviewed one, authored by a colleague unless told otherwise."""

    def __init__(self, *, author: str = "carol") -> None:
        self.posted: list[PrReview] = []
        self.author = author
        self.author_reads: list[str] = []
        self.live_head = _SHA
        self.submit_error: Exception | None = None

    def get_pr_author(self, *, pr_url: str) -> str:
        self.author_reads.append(pr_url)
        return self.author

    @staticmethod
    def current_user() -> str:
        return "owner-login"

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return PrOpenState.OPEN

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = repo, pr_iid
        return []

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = slug, pr_id
        return self.live_head

    @staticmethod
    def fetch_pr_changed_paths(*, slug: str, pr_id: int) -> list[str]:
        _ = slug, pr_id
        return list(_CHANGED)

    @staticmethod
    def get_pr_file_diffs(*, repo: str, pr_iid: int) -> dict[str, str]:
        _ = repo, pr_iid
        return dict.fromkeys(_CHANGED, _ADDED_LINES)

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        _ = repo, pr_iid
        return any(review.marker == marker for review in self.posted)

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        if self.submit_error is not None:
            raise self.submit_error
        self.posted.append(review)
        return {"html_url": f"https://forge.test/{repo}/pull/{pr_iid}#review-{len(self.posted)}"}


class _FindingsSurfaceBase(OwnerNamedCase):
    owner_handle = "owner-login"

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for env in ("T3_OVERLAY_NAME",):
            monkeypatch.delenv(env, raising=False)
        self.monkeypatch = monkeypatch
        self.host = _FakeHost()
        monkeypatch.setattr(
            _repo_visibility,
            "probe_visibility",
            lambda slug: "PRIVATE" if slug == f"gitlab.com/{_SLUG}".lower() else None,
        )
        monkeypatch.setattr(
            CodeHostQuery,
            "for_ref",
            classmethod(lambda cls, ref, **_kwargs: cls(ref, cast("CodeHostBackend", self.host))),
        )
        allow_forge_repos(_SLUG)

    def _allow_posting(self) -> None:
        seed_permitting_posture()

    def _record(self, *, owned_repos: dict[str, list[str]] | None = None, **overrides: object) -> dict[str, object]:
        declared = {"acme": SimpleNamespace(config=SimpleNamespace(owned_repos=owned_repos or _OWNED_ON_GITLAB))}
        kwargs: dict[str, object] = {
            "reviewed_sha": _SHA,
            "verdict": "hold",
            "reviewer_identity": "cold-reviewer",
            "gh_verify_result": "green",
            "blast_class": "logic",
            "findings_json": _FINDINGS,
        }
        kwargs.update(overrides)
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch("teatree.core.merge.host_kind.get_all_overlays", return_value=declared),
        ):
            return cast("dict[str, object]", call_command("review", "record", "76", _SLUG, **kwargs))

    @staticmethod
    def _status(*, head: str = _SHA, checks: str = "green", **kwargs: object) -> dict[str, object]:
        with (
            # `status` reads `live_head_read`, not `live_head_sha`: an UNREADABLE forge answer
            # has to stay distinguishable from a moved head, and the flattened
            # accessor cannot carry that. Patch the richer read the command actually calls.
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.live_head_read", return_value=LiveHeadRead.of(head)),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value=checks),
        ):
            return cast("dict[str, object]", call_command("review", "status", _URL, **kwargs))


_FINDING_LEAD = "A review finding, its severity and its rationale:"


class TestABlockingFindingIsReadBesideTheSeverityRule(_FindingsSurfaceBase):
    def test_only_a_record_on_his_own_repository_reaches_the_decision_model(self) -> None:
        findings = json.dumps(
            [
                {"severity": "high", "summary": "loop never ends", "file": "a.py", "line": 9, "basis": "documentation"},
                {
                    "severity": "high",
                    "summary": "the retry reads a missing branch",
                    "file": "a.py",
                    "line": 12,
                    "basis": "executed",
                    "reproduction": "the retry test fails on the head",
                },
                {"severity": "nit", "kind": "nit", "summary": "rename x", "file": "b.py", "line": 3},
            ]
        )
        for identity, read in (("cold-reviewer-a", 0), ("cold-reviewer-b", 2)):
            if read:
                register_owner_aliases("example-owner")
            with self.subTest(identity), DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
                self._record(findings_json=findings, reviewer_identity=identity)

            findings_read = [body["state"] for body in model.bodies if body["state"].startswith(_FINDING_LEAD)]
            assert len(findings_read) == read
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows() if row["kind"] == "finding_rationale"] == [
            ("finding_rationale", 2),
            ("finding_rationale", 1),
        ]
        assert findings_read[0].endswith("loop never ends\nSeverity: high\nRationale: basis: documentation")


class TestFindingsAreReadable(_FindingsSurfaceBase):
    def test_all_reviewers_standing_holds_are_readable(self) -> None:
        first = self._record()
        second = ReviewVerdict.record(
            pr_id=76,
            slug=_SLUG,
            reviewed_sha=_SHA,
            verdict="hold",
            reviewer_identity="cold-reviewer-b",
            findings=[Finding(severity="major", summary="second blocker", file="c.py", line=4)],
        )

        status = self._status()
        found = cast("dict[str, object]", call_command("review", "findings", _URL))

        assert status["state"] == "not_safe"
        assert status["findings_count"] == found["findings_count"] == 3
        assert {row["summary"] for row in cast("list[dict[str, object]]", found["findings"])} == {
            "unbounded loop",
            "rename x",
            "second blocker",
        }
        assert set(cast("list[int]", found["verdict_ids"])) == {first["verdict_id"], second.pk}

    def test_standing_hold_speaks_in_status_and_findings_after_later_pass(self) -> None:
        held = self._record()
        ReviewVerdict.record(
            pr_id=76,
            slug=_SLUG,
            reviewed_sha=_SHA,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer-b",
        )
        status = self._status()
        assert status["state"] == "not_safe"
        assert status["verdict"] == "hold"
        assert cast("list[dict[str, object]]", status["findings"])[0]["summary"] == "unbounded loop"
        for kwargs in ({}, {"reviewed_sha": _SHA}):
            found = cast("dict[str, object]", call_command("review", "findings", _URL, **kwargs))
            assert found["verdict_id"] == held["verdict_id"]
            assert cast("list[dict[str, object]]", found["findings"])[0]["summary"] == "unbounded loop"

    def test_status_reports_the_findings_not_only_their_count(self) -> None:
        self._record()
        result = self._status()
        findings = cast("list[dict[str, object]]", result["findings"])
        assert result["findings_count"] == 2
        assert [row["summary"] for row in findings] == ["unbounded loop", "rename x"]
        assert findings[0]["file"] == "a.py"
        assert findings[0]["line"] == 9

    def test_status_json_puts_the_full_record_on_stdout(self) -> None:
        self._record()
        out = StringIO()
        with (
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.live_head_read", return_value=LiveHeadRead.of(_SHA)),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"),
        ):
            call_command("review", "status", _URL, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        assert payload["verdict"] == "hold"
        assert [row["summary"] for row in payload["findings"]] == ["unbounded loop", "rename x"]

    def test_findings_command_renders_every_finding(self) -> None:
        self._record()
        result = cast("dict[str, object]", call_command("review", "findings", _URL))
        assert result["findings_count"] == 2
        assert result["verdict"] == "hold"
        assert cast("list[dict[str, object]]", result["findings"])[1]["summary"] == "rename x"

    def test_findings_command_emits_json_on_stdout(self) -> None:
        self._record()
        out = StringIO()
        call_command("review", "findings", _URL, "--json", stdout=out)
        payload = json.loads(out.getvalue())
        assert payload["reviewer_identity"] == "cold-reviewer"
        assert len(payload["findings"]) == 2

    def test_findings_command_can_read_a_specific_reviewed_sha(self) -> None:
        self._record()
        result = cast("dict[str, object]", call_command("review", "findings", _URL, reviewed_sha=_SHA))
        assert result["reviewed_sha"] == _SHA

    def test_findings_command_says_so_when_nothing_is_recorded(self) -> None:
        result = cast("dict[str, object]", call_command("review", "findings", _URL))
        assert result["state"] == "no_verdict"
        assert result["findings_count"] == 0

    def test_findings_command_refuses_an_unparsable_url(self) -> None:
        with pytest.raises(SystemExit):
            call_command("review", "findings", "not-a-pr-url")


class TestFindingsReachThePr(_FindingsSurfaceBase):
    def test_publish_findings_posts_each_standing_hold_once(self) -> None:
        self._record()
        second = ReviewVerdict.record(
            pr_id=76,
            slug=_SLUG,
            reviewed_sha=_SHA,
            verdict="hold",
            reviewer_identity="cold-reviewer-b",
            findings=[Finding(severity="major", summary="second blocker", file="c.py", line=4)],
        )
        self._allow_posting()

        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
        ):
            result = cast("dict[str, object]", call_command("review", "publish-findings", _URL))

        assert result["published"]
        assert len(self.host.posted) == 2
        assert {review.marker for review in self.host.posted} == {
            marker_for(row) for row in ReviewVerdict.objects.filter(pr_id=76)
        }
        assert second.pk in cast("list[int]", result["verdict_ids"])

    def test_recording_a_hold_posts_its_findings_to_the_pr(self) -> None:
        self._allow_posting()
        result = self._record()
        assert result["findings_published"]
        assert len(self.host.posted) == 1
        review = self.host.posted[0]
        assert [(c.path, c.line) for c in review.comments] == [("a.py", 9)]
        assert "rename x" in review.body

    def test_recording_a_pass_arms_the_merge_critic_before_sweep(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=_URL, repo=_SLUG, iid="76")
        with (
            patch("teatree.loop.sweep_on_demand.trigger_sweep_for_verdict", return_value=None),
            patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self._record(verdict="merge_safe", findings_json="[]", ticket_id=ticket.pk)

        assert result["verdict"] == "merge_safe"
        claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_SHA)
        assert claim.task is not None
        assert claim.task.phase == "critic_reviewing"

    def test_recording_on_an_own_pr_posts_nothing_and_says_code_review(self) -> None:
        self._allow_posting()
        self.host = _FakeHost(author="owner-login")
        result = self._record()
        assert not result["findings_published"]
        assert CODE_REVIEW in cast("str", result["findings_publish_note"])
        assert not self.host.posted

    def test_recording_reads_the_author_on_the_host_that_serves_the_repo(self) -> None:
        self._allow_posting()
        self._record(owned_repos={"gitlab.selfhost.example": ["example-owner"]})
        assert self.host.author_reads == [f"https://gitlab.selfhost.example/{_SLUG}/-/merge_requests/76"]

    def test_recording_on_a_repo_with_no_declared_forge_posts_nothing_and_says_why(self) -> None:
        self._allow_posting()
        result = self._record(owned_repos={"gitlab.com": ["someone-else"]})
        assert not result["findings_published"]
        assert "forge hosting" in cast("str", result["findings_publish_note"])
        assert not self.host.author_reads
        assert not self.host.posted

    def test_publish_findings_reads_the_author_at_the_url_it_was_given(self) -> None:
        self._record()
        self.host.author_reads.clear()
        url = f"https://gitlab.selfhost.example/{_SLUG}/-/merge_requests/76"

        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
        ):
            call_command("review", "publish-findings", url)

        assert self.host.author_reads == [url]

    def test_publish_findings_does_not_post_a_second_copy(self) -> None:
        self._allow_posting()
        self._record()
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
        ):
            result = cast("dict[str, object]", call_command("review", "publish-findings", _URL))
        assert result["skipped_existing"]
        assert len(self.host.posted) == 1

    def test_publish_findings_backfills_a_verdict_recorded_while_blocked(self) -> None:
        self._record()
        assert not self.host.posted

        self._allow_posting()
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
        ):
            result = cast("dict[str, object]", call_command("review", "publish-findings", _URL))

        assert result["published"]
        assert len(self.host.posted) == 1
        verdict = ReviewVerdict.objects.get(slug=_SLUG, pr_id=76)
        assert self.host.posted[0].marker == marker_for(verdict)

    def test_a_withheld_post_is_reported_on_the_record_result(self) -> None:
        result = self._record()
        assert result["recorded"]
        assert not result["findings_published"]
        assert "post_review_findings" in cast("str", result["findings_publish_note"])

    def test_publish_findings_reports_when_no_verdict_exists(self) -> None:
        result = cast("dict[str, object]", call_command("review", "publish-findings", _URL))
        assert not result["published"]
        assert "nothing to publish" in cast("str", result["note"])

    def test_a_recorded_verdict_survives_a_forge_failure(self) -> None:
        self._allow_posting()
        self.host.submit_error = RuntimeError("forge down")

        result = self._record()

        assert result["recorded"]
        assert not result["findings_published"]
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=76).exists()


class TestAHeadlessHoldReachesTheSamePr(_FindingsSurfaceBase):
    """The headless envelope path posts a HOLD's findings through the seam ``review record`` uses."""

    _NEW_HEAD = "b" * 40

    def _task(self, *, head: str = _SHA) -> Task:
        ticket, _ = Ticket.objects.get_or_create(
            issue_url=_URL, defaults={"role": Ticket.Role.REVIEWER, "overlay": "t3-teatree"}
        )
        ticket.merge_extra(set_keys={"reviewed_sha": head})
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="headless-reviewer")
        return task

    @staticmethod
    def _envelope(*, verdict: str = "hold", sha: str = _SHA) -> dict[str, object]:
        return {
            "summary": "Independent cold review.",
            "review_verdict": {
                "verdict": verdict,
                "reviewed_sha": sha,
                "reviewer_identity": "cold-reviewer",
                "gh_verify_result": "green",
                "blast_class": "logic",
                "findings": [
                    {
                        "severity": "blocker",
                        "summary": "unbounded loop",
                        "file": "a.py",
                        "line": 9,
                        "reproduction": "pytest tests/test_loop.py: failed",
                    }
                    if verdict == "hold"
                    else {"severity": "nit", "kind": "nit", "summary": "rename x", "file": "a.py", "line": 9}
                ],
            },
            "review_context": {
                "work_item": _URL,
                "documents": ["specs/reviewed-requirements.md"],
                "analysis": "Compared the diff and acceptance criteria to the downloaded requirements.",
            },
        }

    def _record_headless(self, task: Task, envelope: dict[str, object]) -> str:
        declared = {"acme": SimpleNamespace(config=SimpleNamespace(owned_repos=_OWNED_ON_GITLAB))}
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch("teatree.core.merge.host_kind.get_all_overlays", return_value=declared),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return record_result_envelope(task, envelope, phase="reviewing").error

    def test_a_hold_on_a_colleague_pr_posts_one_inline_review(self) -> None:
        self._allow_posting()

        error = self._record_headless(self._task(), self._envelope())

        assert error == ""
        verdict = ReviewVerdict.objects.get(slug=_SLUG, pr_id=76)
        assert [review.marker for review in self.host.posted] == [marker_for(verdict)]
        assert [(c.path, c.line) for c in self.host.posted[0].comments] == [("a.py", 9)]

    def test_the_same_head_and_reviewer_again_posts_no_second_review(self) -> None:
        self._allow_posting()
        self._record_headless(self._task(), self._envelope())

        self._record_headless(self._task(), self._envelope())

        assert len(self.host.posted) == 1

    def test_a_new_head_posts_a_fresh_review(self) -> None:
        self._allow_posting()
        self._record_headless(self._task(), self._envelope())

        self.host.live_head = self._NEW_HEAD
        self._record_headless(self._task(head=self._NEW_HEAD), self._envelope(sha=self._NEW_HEAD))

        assert len(self.host.posted) == 2
        assert {review.commit_sha for review in self.host.posted} == {_SHA, self._NEW_HEAD}

    def test_review_record_then_the_envelope_at_one_head_and_reviewer_post_once(self) -> None:
        self._allow_posting()
        self._record()

        self._record_headless(self._task(), self._envelope())

        assert len(self.host.posted) == 1

    def test_a_hold_on_an_own_pr_posts_nothing_and_still_records(self) -> None:
        self._allow_posting()
        self.host = _FakeHost(author="owner-login")

        error = self._record_headless(self._task(), self._envelope())

        assert error == ""
        assert not self.host.posted
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=76).exists()

    def test_a_merge_safe_verdict_posts_nothing_because_its_findings_are_nits(self) -> None:
        self._allow_posting()

        with patch("teatree.core.review.nit_publish.publish_nits"):
            self._record_headless(self._task(), self._envelope(verdict="merge_safe"))

        assert not self.host.posted

    def test_a_forge_failure_neither_fails_the_attempt_nor_discards_the_verdict(self) -> None:
        self._allow_posting()
        task = self._task()
        self.host.submit_error = RuntimeError("forge down")

        error = self._record_headless(task, self._envelope())

        assert error == ""
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=76).exists()
        task.ticket.refresh_from_db()
        outcome = task.ticket.extra["findings_publication"][_SHA]
        assert outcome["published"] is False
        assert "forge down" in outcome["note"]


class TestPublishedFindingsPassTheCommentChecks(_FindingsSurfaceBase):
    """A published findings comment passes ``review post-comment``'s checks or is withheld."""

    def test_recording_a_verdict_with_an_unbacked_claim_withholds_it(self) -> None:
        self._allow_posting()
        findings = json.dumps(
            [{"severity": "minor", "kind": "nit", "summary": "the retry helper is missing", "file": "c.py", "line": 30}]
        )
        with patch("teatree.loop.sweep_on_demand._sweep_scanner_for_overlay", return_value=None):
            result = self._record(verdict="merge_safe", findings_json=findings)

        assert result["recorded"]
        assert not result["findings_published"]
        assert "unbacked claim" in cast("str", result["findings_publish_note"])
        assert not self.host.posted

    def test_publish_findings_reports_a_leak_block_instead_of_raising(self) -> None:
        self._allow_posting()
        ReviewVerdict.objects.create(
            slug="pub/repo",
            pr_id=76,
            reviewed_sha=_SHA,
            verdict="hold",
            reviewer_identity="cold-reviewer",
            findings=[{"severity": "blocker", "summary": "quartzbridge-shop secret in the log"}],
            blast_class="logic",
            gh_verify_result="green",
        )
        with (
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=self.host),
            publishing_to(self.host),
        ):
            result = cast(
                "dict[str, object]",
                call_command("review", "publish-findings", "https://gitlab.com/pub/repo/-/merge_requests/76"),
            )

        assert not result["published"]
        assert result["error"]
        assert not self.host.posted


class TestUnrenderableFindingsAreLoud(_FindingsSurfaceBase):
    def test_a_non_object_finding_is_refused_at_record_time(self) -> None:
        # A `record` refusal EXITS non-zero on every caller, not only from argv:
        # an `{"error": …}` return prints and exits 0 for the in-process one.
        err = StringIO()
        with pytest.raises(SystemExit) as exc:
            self._record(findings_json='[{"severity": "nit", "kind": "nit", "summary": "ok"}, 7]', stderr=err)
        assert exc.value.code == 1
        assert "element 1 is int" in err.getvalue()
        assert not ReviewVerdict.objects.exists()

    def test_a_persisted_unrenderable_payload_refuses_rather_than_rendering_a_count(self) -> None:
        self._record()
        ReviewVerdict.objects.filter(slug=_SLUG, pr_id=76).update(
            findings=[{"severity": "nit", "kind": "nit", "summary": "ok"}, "corrupt"]
        )
        with pytest.raises(Exception, match="not an object"):
            call_command("review", "findings", _URL)

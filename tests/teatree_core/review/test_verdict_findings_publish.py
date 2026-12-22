"""A verdict's findings reach a colleague's PR, never the factory's own, or the refusal is loud.

The publish is idempotent by a hidden marker, passes the same comment checks as
``review post-comment``, routes through the leak / send-proxy chokepoint, and is
gated by the on-behalf pre-gate. Every path that does NOT post names its own
reason: the failure mode this forecloses is a ``findings_count`` with nothing
behind it and nothing said about why.
"""

from collections.abc import Mapping
from subprocess import TimeoutExpired
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.core.backend_protocols import (
    HEAD_SHA_UNREADABLE,
    PartialReviewPublishError,
    PrOpenState,
    PrReview,
    PrReviewComment,
)
from teatree.core.modelkit.task_failure_taxonomy import classify_failure, is_environmental
from teatree.core.models import (
    ConfigSetting,
    OnBehalfApproval,
    OnBehalfAudit,
    PullRequest,
    ReviewVerdict,
    SendAudit,
    Session,
    Task,
    Ticket,
)
from teatree.core.overlay import OverlayConfig
from teatree.core.review.verdict_findings import marker_for
from teatree.core.review.verdict_findings_publish import (
    ACTION,
    FindingsPublishError,
    PublishOutcome,
    describe_outcome,
    publish_hold_findings,
    publish_on_record,
    publish_verdict_findings,
    retry_hold_findings,
    unpostable_blocker_refusal,
)
from teatree.core.send_proxy import OutboundLeakError
from teatree.hooks import _repo_visibility
from teatree.loop.scanners.my_prs import MyPrsScanner
from teatree.types import RawAPIDict
from tests._decision_model_kit import DecisionModelStub, choosing
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture, seed_permitting_posture
from tests.teatree_core.conftest import CommandOverlay
from tests.teatree_core.review.test_self_review_note import standing_hold_note

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_SHA = "e" * 40
_PRIVATE_SLUG = "example-owner/widgets"
_PR_URL = f"https://gitlab.com/{_PRIVATE_SLUG}/-/merge_requests/76"
_SELF = "owner-login"
_BOT = "factory-bot"
_COLLEAGUE = "carol"
_LONG_SUMMARY = "word " * 210
_TODO_DIFF = "@@ -9,0 +10,4 @@\n+def retry():\n+    pass\n+    # TODO: bound the retry loop\n+    return\n"
_DIFF = "@@ -0,0 +1,20 @@\n" + "".join(f"+line {number}\n" for number in range(1, 21))


class _FakeHost:
    """The forge surface the publish uses — every submitted review is recorded."""

    def __init__(self, *, author: str = _COLLEAGUE, live_head: str = _SHA) -> None:
        self.reviews: list[PrReview] = []
        self.notes: list[str] = []
        self.author = author
        self.live_head = live_head
        self.diff_reads = 0
        self.patches: Mapping[str, str | None] = {"a.py": _DIFF, "b.py": _DIFF}
        self.open_state = PrOpenState.OPEN
        self.threads: list[RawAPIDict] = []

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return self.open_state

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = repo, pr_iid
        return self.threads

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return self.author

    def current_user(self) -> str:
        return _SELF

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = slug, pr_id
        return self.live_head

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        _ = repo, pr_iid
        return any(review.marker == marker for review in self.reviews)

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> Mapping[str, str | None]:
        _ = repo, pr_iid
        self.diff_reads += 1
        return self.patches

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = repo, pr_iid
        return [{"id": index, "body": note} for index, note in enumerate(self.notes, start=1)]

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        _ = repo, pr_iid
        self.notes.append(body)
        return {"id": len(self.notes)}

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        _ = repo, pr_iid
        self.notes[comment_id - 1] = body
        return {"id": comment_id}

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        self.reviews.append(review)
        ours = {"username": _SELF}
        self.threads += [
            {"id": f"t{index}", "notes": [{"body": item.body, "author": ours, "path": item.path, "line": item.line}]}
            for index, item in enumerate(review.comments, start=len(self.threads))
        ]
        if review.body:
            self.threads.append({"id": "summary", "notes": [{"body": review.body, "author": ours}]})
        last = self.threads[-1]["notes"][0]
        last["body"] = f"{last['body']}\n\n{review.marker}"
        return {"html_url": f"https://forge.test/{repo}/pull/{pr_iid}#review-{len(self.reviews)}"}


class _RefusingHost(_FakeHost):
    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        _ = repo, pr_iid, review
        return {"error": "Unprocessable Entity: line must be part of the diff"}


class _RaisingHost(_FakeHost):
    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        _ = repo, pr_iid, review
        msg = "gh api exited 1"
        raise RuntimeError(msg)


class _EditRefusingHost(_FakeHost):
    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        _ = repo, pr_iid, comment_id, body
        return {"error": "403 Forbidden"}


class _PartialHost(_FakeHost):
    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        _ = repo, pr_iid, review
        raise PartialReviewPublishError(landed=1, total=3)


class _VanishingHost(_FakeHost):
    """Accepts the submit but never shows it on a re-read."""

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        _ = review
        return {"html_url": f"https://forge.test/{repo}/pull/{pr_iid}#review-1"}


class _UnreadableHost(_FakeHost):
    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        msg = "forge unreachable"
        raise RuntimeError(msg)


class _StalledHeadHost(_FakeHost):
    """A stalled ``gh`` read raises ``TimeoutExpired`` — not a ``RuntimeError``, not an ``OSError``."""

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        raise TimeoutExpired(["gh", "pr", "view", str(pr_id), "--repo", slug], 60.0)


class _UnreadableDiffHost(_FakeHost):
    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str]:
        msg = "forge unreachable"
        raise RuntimeError(msg)


class _UnreadableAuthorHost(_FakeHost):
    def get_pr_author(self, *, pr_url: str) -> str:
        msg = "forge unreachable"
        raise RuntimeError(msg)


class _UnreadableLoginHost(_FakeHost):
    def current_user(self) -> str:
        msg = "forge unreachable"
        raise RuntimeError(msg)


class _BotTokenHost(_FakeHost):
    def current_user(self) -> str:
        return _BOT


class _OmittedPatchHost(_FakeHost):
    """A forge that withholds a file's diff reports no patch for it."""

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> Mapping[str, str | None]:
        return {"a.py": None}


class _PublishBase(TestCase):
    """Isolate the on-behalf env so the DB store is the sole config tier."""

    @classmethod
    def setUpTestData(cls) -> None:
        register_owner_aliases(_SELF)

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{_PRIVATE_SLUG}"])
        self.monkeypatch = monkeypatch

    @staticmethod
    def _verdict(
        findings: list[object] | None = None, *, slug: str = _PRIVATE_SLUG, verdict: str = "hold", sha: str = _SHA
    ) -> ReviewVerdict:
        return ReviewVerdict.objects.create(
            slug=slug,
            pr_id=76,
            reviewed_sha=sha,
            verdict=verdict,
            reviewer_identity="cold-reviewer",
            findings=findings if findings is not None else [{"severity": "blocker", "summary": "unbounded loop"}],
            blast_class="logic",
            gh_verify_result="green",
        )

    def _forge_proves_private(self) -> None:
        self.monkeypatch.setattr(
            _repo_visibility,
            "probe_visibility",
            lambda slug: "PRIVATE" if slug == f"gitlab.com/{_PRIVATE_SLUG}".lower() else None,
        )

    def _allow_posting(self) -> None:
        seed_permitting_posture()
        self._forge_proves_private()


class TestPublishReachesThePr(_PublishBase):
    def test_findings_are_submitted_as_one_inline_review(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [
                {"severity": "blocker", "summary": "unbounded loop", "file": "a.py", "line": 9},
                {"severity": "minor", "summary": "log the retry", "file": "", "line": 0},
            ]
        )
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert outcome.published
        assert len(host.reviews) == 1
        review = host.reviews[0]
        assert review.comments == (PrReviewComment(path="a.py", line=9, body="unbounded loop"),)
        assert "log the retry" not in review.body
        assert review.marker == marker_for(verdict)
        assert review.commit_sha == _SHA
        assert outcome.comment_url.startswith("https://forge.test/")

    def test_a_second_publish_does_not_duplicate_the_review(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        host = _FakeHost()

        publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
        second = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert second.skipped_existing
        assert not second.published
        assert len(host.reviews) == 1

    def test_a_row_built_from_the_plan_is_in_no_text_sent_to_a_colleagues_merge_request(self) -> None:
        self._allow_posting()
        blocker = {"severity": "blocker", "summary": "unbounded loop", "file": "a.py", "line": 9}
        host = _FakeHost()

        mixed = publish_verdict_findings(self._verdict([blocker, _PLAN_ROW]), pr_url=_PR_URL, backend=host)
        only_rows = publish_verdict_findings(
            self._verdict([_PLAN_ROW], sha="2" * 40), pr_url=_PR_URL, backend=_FakeHost(live_head="2" * 40)
        )

        assert mixed.published
        [review] = host.reviews
        sent = [review.body, *(comment.body for comment in review.comments), *host.notes]
        assert [comment.body for comment in review.comments] == ["unbounded loop"]
        assert all("criterion" not in text.casefold() and "plan" not in text.casefold() for text in sent)
        assert not only_rows.published
        assert "only notes for the factory" in only_rows.note

    def test_equivalent_findings_at_one_head_post_once_across_reviewer_identities(self) -> None:
        self._allow_posting()
        first = self._verdict()
        second = ReviewVerdict.objects.create(
            slug=first.slug,
            pr_id=first.pr_id,
            reviewed_sha=first.reviewed_sha,
            verdict=first.verdict,
            reviewer_identity="second-cold-reviewer",
            reviewer_identity_normalized="second-cold-reviewer",
            findings=first.findings,
            blast_class=first.blast_class,
            gh_verify_result=first.gh_verify_result,
        )
        host = _FakeHost()

        first_outcome = publish_verdict_findings(first, pr_url=_PR_URL, backend=host)
        second_outcome = publish_verdict_findings(second, pr_url=_PR_URL, backend=host)

        assert ReviewVerdict.objects.filter(slug=_PRIVATE_SLUG, pr_id=76, reviewed_sha=_SHA).count() == 2
        assert first_outcome.published
        assert second_outcome.skipped_existing
        assert len(host.reviews) == 1

        second.findings = [{"severity": "blocker", "summary": "a separate defect"}]
        second.save(update_fields=["findings"])
        changed_outcome = publish_verdict_findings(second, pr_url=_PR_URL, backend=host)
        assert changed_outcome.published
        assert len(host.reviews) == 2

    def test_recorder_hold_review_omits_nits_owned_by_the_nit_lane(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [
                {"severity": "blocker", "summary": "unbounded loop", "file": "a.py", "line": 9},
                {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 10},
            ]
        )
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host, include_nits=False)

        assert outcome.published
        assert len(host.reviews) == 1
        assert host.reviews[0].comments == (PrReviewComment(path="a.py", line=9, body="unbounded loop"),)

    def test_nit_only_recorder_review_names_its_empty_inline_selection(self) -> None:
        self._allow_posting()
        verdict = self._verdict([{"severity": "nit", "kind": "nit", "summary": "rename helper"}])
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host, include_nits=False)

        assert not outcome.published
        assert "no inline findings" in outcome.note
        assert not host.reviews

    def test_a_verdict_with_no_findings_posts_nothing_and_says_so(self) -> None:
        self._allow_posting()
        host = _FakeHost()

        outcome = publish_verdict_findings(self._verdict([]), pr_url=_PR_URL, backend=host)

        assert not outcome.published
        assert not host.reviews
        assert "no findings" in outcome.note

    def test_an_unknown_forge_withholds_before_any_forge_read(self) -> None:
        self._allow_posting()
        host = _UnreadableAuthorHost()

        outcome = publish_verdict_findings(self._verdict(), pr_url="", backend=host)

        assert not host.reviews
        assert "the forge hosting example-owner/widgets is unknown" in outcome.blocked_reason

    def test_a_moved_head_withholds_the_review(self) -> None:
        self._allow_posting()
        host = _FakeHost(live_head="f" * 40)

        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert not host.reviews
        assert "head moved" in outcome.blocked_reason

    def test_an_unreadable_head_withholds_the_review_naming_it_unreadable(self) -> None:
        self._allow_posting()
        host = _FakeHost(live_head=HEAD_SHA_UNREADABLE)

        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert not host.reviews
        assert "head unreadable" in outcome.blocked_reason
        assert "\x00" not in outcome.blocked_reason


class TestHoldFindingsReachAColleaguePrFromAWorker(_PublishBase):
    """A worker has no ``T3_OVERLAY_NAME``: the host comes from the overlay the verdict's ticket names."""

    def _hold(self, findings: list[object] | None = None) -> ReviewVerdict:
        verdict = self._verdict(findings)
        verdict.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        verdict.save()
        return verdict

    def _publish(self, verdict: ReviewVerdict, host: _FakeHost | None) -> tuple[bool, str, list[str]]:
        self.monkeypatch.setattr("teatree.core.backend_factory.code_host_from_overlay", lambda *_a, **_k: None)
        with (
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
            patch("teatree.core.notify.notify_user") as dm,
        ):
            provider.return_value.get_code_host_for_url.return_value = host
            published, line = publish_on_record(verdict, include_nits=False)
        return published, line, [call.args[0] for call in dm.call_args_list]

    def test_a_hold_is_posted_inline_and_the_owner_is_told_once(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        verdict = self._hold(
            [
                {"severity": "blocker", "summary": "unbounded loop", "file": "a.py", "line": 9},
                {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 10},
            ]
        )

        published, _line, dms = self._publish(verdict, host)

        assert published
        assert [comment.body for review in host.reviews for comment in review.comments] == ["unbounded loop"]
        assert len(dms) == 1
        assert "are posted as inline comments" in dms[0]

    def test_an_unconfigured_ticket_host_withholds_the_review_and_tells_the_owner(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        verdict = self._hold()
        with (
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=host) as fallback,
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
            patch("teatree.core.notify.notify_user") as dm,
        ):
            provider.return_value.get_code_host_for_url.side_effect = ImproperlyConfigured("ticket host unavailable")
            published, line = publish_on_record(verdict, include_nits=False)

        assert not published
        assert "no code-host backend resolved" in line
        fallback.assert_not_called()
        assert host.reviews == []
        assert len(dm.call_args_list) == 1

    def test_a_host_that_cannot_be_resolved_degrades_and_the_owner_is_told_once(self) -> None:
        self._allow_posting()
        verdict = self._hold()

        published, line, dms = self._publish(verdict, None)

        assert not published
        assert "no code-host backend resolved" in line
        assert len(dms) == 1
        assert "were NOT posted" in dms[0]

    def test_a_state_that_cannot_be_read_then_a_missing_host_are_each_told_to_the_owner_once(self) -> None:
        self._allow_posting()
        verdict = self._hold()
        unreadable = _FakeHost()
        unreadable.open_state = PrOpenState.UNKNOWN
        told: dict[str, str] = {}
        self.monkeypatch.setattr("teatree.core.backend_factory.code_host_from_overlay", lambda *_a, **_k: None)

        for host in (unreadable, unreadable, None, None):
            with (
                patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
                patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
                patch(
                    "teatree.core.notify.notify_user",
                    side_effect=lambda text, *, idempotency_key, **_kw: told.setdefault(idempotency_key, text),
                ),
            ):
                provider.return_value.get_code_host_for_url.return_value = host
                publish_on_record(verdict, include_nits=False)

        headlines = [text.splitlines()[0] for text in told.values()]
        assert len(headlines) == 2, headlines
        assert "could not be read" in headlines[0]
        assert "no code-host backend resolved" in headlines[1]

    def test_a_posting_gate_block_still_tells_the_owner_once(self) -> None:
        seed_forbidding_posture()
        self._forge_proves_private()
        host = _FakeHost()
        verdict = self._hold()

        published, line, dms = self._publish(verdict, host)

        assert not published
        assert "findings NOT posted (gate)" in line
        assert not host.reviews
        assert len(dms) == 1
        assert "on-behalf gate" in dms[0]

    def test_a_clean_verdict_with_nits_does_not_tell_the_owner(self) -> None:
        self._allow_posting()
        verdict = self._hold(
            [{"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 10}]
        )
        verdict.verdict = "merge_safe"
        verdict.save()

        with (
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
            patch("teatree.core.notify.notify_user") as dm,
        ):
            provider.return_value.get_code_host_for_url.return_value = _FakeHost()
            publish_on_record(verdict)

        dm.assert_not_called()


def _listing_of_our_tokens_merge_request() -> MagicMock:
    host = MagicMock(forge="gitlab")
    host.current_user.return_value = _SELF
    host.get_repo.return_value = {"id": 42}
    host.list_my_prs.return_value = [
        {
            "iid": 76,
            "title": "Our change",
            "web_url": _PR_URL,
            "sha": _SHA,
            "head_pipeline": {"status": "success"},
            "user_notes_count": 1,
            "author": {"username": _SELF},
        }
    ]
    host.list_pr_discussions.return_value = [
        {"notes": [{"id": 7, "resolvable": True, "resolved": False, "author": {"username": _COLLEAGUE}}]}
    ]
    return host


_PLAN_ROW = {
    "severity": "major",
    "kind": "blocking",
    "basis": "rubric_row",
    "summary": "Acceptance criterion #2 is graded FAIL. Criterion: the plan names every migration.",
}


class TestSelfAuthoredPrGetsOnlyANote(_PublishBase):
    @pytest.fixture(autouse=True)
    def _dms(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dms: list[str] = []
        monkeypatch.setattr("teatree.core.notify.notify_user", lambda text, **_kw: self.dms.append(text))

    def test_a_hold_on_an_own_pr_posts_nothing_tells_the_owner_once_and_a_pass_posts_one_note(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF, live_head="1" * 40)
        hold = self._verdict([{"severity": "blocker", "summary": "unbounded loop"}, _PLAN_ROW], sha="1" * 40)

        with patch("teatree.core.notify.notify_user") as dm:
            held = publish_verdict_findings(hold, pr_url=_PR_URL, backend=host)
            again = publish_verdict_findings(hold, pr_url=_PR_URL, backend=host)
        assert host.notes == []
        assert len({call.kwargs["idempotency_key"] for call in dm.call_args_list}) == 1
        told = dm.call_args_list[0].args[0]
        host.live_head = "2" * 40
        passed = publish_verdict_findings(
            self._verdict(verdict="merge_safe", sha="2" * 40), pr_url=_PR_URL, backend=host
        )

        for outcome in (held, again, passed):
            assert (outcome.self_review, outcome.published, outcome.blocked_reason) == (True, False, "")
        assert "kept off the merge request" in held.note
        assert "code review note posted" in passed.note
        [note] = host.notes
        assert f"sha={'2' * 40} verdict=merge_safe" in note
        assert len(note.splitlines()) == 2
        assert not host.reviews
        assert "after it opened; no fix round starts: no ticket of ours owns it yet." in told
        assert "unbounded loop" in told
        assert str(_PLAN_ROW["summary"]) in told

    def test_a_hold_retires_the_hold_note_an_earlier_head_left_standing(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF, live_head="2" * 40)
        host.notes.append(standing_hold_note("1" * 40))

        held = publish_verdict_findings(self._verdict(sha="2" * 40), pr_url=_PR_URL, backend=host)

        assert "code review note retired" in held.note
        [note] = host.notes
        assert "replaced by a later review" in note
        assert "hold" not in note
        assert "the retry never stops" not in note

    def test_the_owner_is_told_a_fix_round_starts_when_a_ticket_of_ours_owns_the_held_merge_request(self) -> None:
        self._allow_posting()
        ticket = Ticket.objects.create(
            issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED
        )
        PullRequest.objects.record_opened(ticket=ticket, url=_PR_URL)

        publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost(author=_SELF))

        [told] = self.dms
        assert "after it opened; a fix round is requested on it." in told

    def test_a_hold_on_an_author_row_keyed_on_the_merge_request_asks_for_the_round_that_row_runs(self) -> None:
        self._allow_posting()
        Ticket.objects.create(
            issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED
        )

        publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost(author=_SELF))

        [told] = self.dms
        assert "no fix round starts" not in told

    def test_a_hold_on_what_our_token_wrote_asks_for_the_round_the_scan_of_its_findings_asks_for(self) -> None:
        self._allow_posting()
        ticket = Ticket.objects.create(
            issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED
        )
        PullRequest.objects.record_opened(ticket=ticket, url=_PR_URL)

        publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost(author=_SELF))
        (signal,) = MyPrsScanner(host=_listing_of_our_tokens_merge_request()).scan()

        [told] = self.dms
        assert "no fix round starts" not in told
        assert signal.kind == "my_pr.findings_to_fix"

    def test_the_owner_is_told_no_fix_round_starts_while_a_fix_is_already_open_on_its_ticket(self) -> None:
        self._allow_posting()
        ticket = Ticket.objects.create(
            issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED
        )
        PullRequest.objects.record_opened(ticket=ticket, url=_PR_URL)
        Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="debugging")

        publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost(author=_SELF))

        [told] = self.dms
        assert f"no fix round starts: a fix is already open on ticket {ticket.pk}." in told

    def test_the_owner_is_told_no_fix_round_starts_on_a_head_that_moved_since_the_review(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF, live_head="2" * 40)

        outcome = publish_verdict_findings(self._verdict(sha="1" * 40), pr_url=_PR_URL, backend=host)

        assert outcome.blocked_reason == "head moved: reviewed 11111111, live 22222222"
        [told] = self.dms
        assert "no fix round starts: head moved: reviewed 11111111, live 22222222." in told

    def test_a_passing_verdict_the_run_records_takes_over_the_standing_hold_note(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF, live_head="1" * 40)
        publish_verdict_findings(self._verdict(sha="1" * 40), pr_url=_PR_URL, backend=host)
        host.notes.append(standing_hold_note("1" * 40))
        host.live_head = "2" * 40
        ticket = Ticket.objects.create(issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.REVIEWER)

        with (
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=host),
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
        ):
            publish_hold_findings(ticket, self._verdict([], verdict="merge_safe", sha="2" * 40))

        [note] = host.notes
        assert "**Code review: merge_safe**" in note

    def test_a_passing_verdict_with_no_earlier_hold_reaches_no_forge(self) -> None:
        ticket = Ticket.objects.create(issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.REVIEWER)

        with patch("teatree.core.review.verdict_findings_publish._resolve_backend") as resolve:
            publish_hold_findings(ticket, self._verdict([], verdict="merge_safe"))

        resolve.assert_not_called()

    def test_an_own_pr_is_not_noted_twice_at_one_head(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF)
        verdict = self._verdict(verdict="merge_safe")

        publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
        again = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert len(host.notes) == 1
        assert again.skipped_existing
        assert "already present" in again.note

    def test_a_hold_after_a_passing_note_at_the_same_head_retires_that_note(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF)
        publish_verdict_findings(self._verdict(verdict="merge_safe"), pr_url=_PR_URL, backend=host)

        held = publish_verdict_findings(self._verdict(verdict="hold"), pr_url=_PR_URL, backend=host)

        assert "code review note retired" in held.note
        assert not held.skipped_existing
        [note] = host.notes
        assert "merge_safe" not in note
        assert "hold" not in note

    def test_a_hold_with_no_note_to_retire_says_nothing_was_posted(self) -> None:
        self._allow_posting()
        hold = self._verdict()

        outcome = publish_verdict_findings(hold, pr_url=_PR_URL, backend=_FakeHost(author=_SELF))

        described = describe_outcome(hold, outcome)
        assert (outcome.published, outcome.skipped_existing, outcome.self_review) == (False, False, True)
        assert "already posted" not in described
        assert "kept off the merge request" in described

    def test_a_note_the_forge_refuses_to_retire_sends_the_owner_no_second_message(self) -> None:
        self._allow_posting()
        host = _EditRefusingHost(author=_SELF)
        host.notes.append(standing_hold_note("1" * 40))

        with (
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=host),
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
        ):
            published, note = publish_on_record(self._verdict())

        assert not published
        assert not [dm for dm in self.dms if "NOT posted" in dm]
        assert len(self.dms) == 1
        assert "not retired" in note

    def test_an_unverified_review_leaves_the_passing_note_of_its_head_standing(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF)
        publish_verdict_findings(self._verdict(verdict="merge_safe"), pr_url=_PR_URL, backend=host)
        self._verdict(sha="1" * 40)
        ticket = Ticket.objects.create(issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.REVIEWER)
        unverified = self._verdict(verdict="unverified")

        with (
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=host),
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
        ):
            publish_hold_findings(ticket, unverified)
            publish_verdict_findings(unverified, pr_url=_PR_URL, backend=host)

        [note] = host.notes
        assert f"sha={_SHA} verdict=merge_safe" in note

    def test_an_own_pr_whose_head_moved_gets_no_note(self) -> None:
        self._allow_posting()
        host = _FakeHost(author=_SELF, live_head="9" * 40)

        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert "head moved" in outcome.blocked_reason
        assert not host.notes

    def test_a_ticket_overlay_alias_gets_a_self_review_even_when_the_url_resolves_elsewhere(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        verdict.ticket = Ticket.objects.create(overlay="review-work", issue_url=_PR_URL)
        self.monkeypatch.setattr(
            "teatree.core.self_forge_identities._configured_aliases",
            lambda overlay: ("local-owner",) if overlay == "review-work" else ("different-owner",),
        )
        host = _FakeHost(author="local-owner")
        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
        assert outcome.self_review
        assert not host.reviews

    def test_an_own_pr_whose_author_login_differs_only_in_case_gets_nothing(self) -> None:
        self._allow_posting()
        host = _FakeHost(author="Owner-Login")

        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert outcome.self_review
        assert not host.reviews
        assert len(self.dms) == 1

    def test_an_own_pr_is_not_published_even_when_the_on_behalf_gate_would_block(self) -> None:
        self._forge_proves_private()
        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost(author=_SELF))
        assert outcome.self_review
        assert len(self.dms) == 1

    def test_an_unreadable_author_withholds_without_a_dm(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        for host in (_UnreadableAuthorHost(), _FakeHost(author="")):
            outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
            assert not host.reviews
            assert "could not be read" in outcome.blocked_reason
        assert not self.dms

    def test_an_own_pr_is_withheld_when_our_own_login_cannot_be_read(self) -> None:
        self._allow_posting()
        self.monkeypatch.setattr("teatree.core.self_forge_identities._configured_aliases", lambda _scope: ())
        host = _UnreadableLoginHost(author=_SELF)

        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert not outcome.published
        assert "could not be confirmed" in outcome.blocked_reason
        assert not host.reviews
        assert not self.dms

    def test_a_bot_token_with_no_owner_alias_cannot_tell_the_owner_from_a_colleague(self) -> None:
        self._allow_posting()
        self.monkeypatch.setattr("teatree.core.self_forge_identities._configured_aliases", lambda _scope: ())
        self.monkeypatch.setattr("teatree.core.self_forge_identities.declared_identities_for_url", lambda _url: (_BOT,))
        own, bots = _BotTokenHost(author=_SELF), _BotTokenHost(author=_BOT)

        withheld = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=own)
        skipped = publish_verdict_findings(self._verdict(sha="3" * 40), pr_url=_PR_URL, backend=bots)

        assert "could not be confirmed" in withheld.blocked_reason
        assert skipped.self_review
        assert not own.reviews
        assert not bots.reviews
        assert len(self.dms) == 1


class TestPublishFailsLoud(_PublishBase):
    def test_ticketless_publication_selects_the_overlay_for_the_requests_forge(self) -> None:
        self._allow_posting()
        other = CommandOverlay()
        other.config = OverlayConfig(gitlab_url="https://gitlab.example.com", workspace_repos=[_PRIVATE_SLUG])
        matching = CommandOverlay()
        matching.config = OverlayConfig(gitlab_url="https://gitlab.com", workspace_repos=[_PRIVATE_SLUG])
        host = _FakeHost()

        with (
            patch(
                "teatree.core.overlay_loader._discover_overlays", return_value={"other": other, "matching": matching}
            ),
            patch("teatree.backends.loader._host_backend", return_value=host),
        ):
            outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL)

        assert outcome.published
        assert len(host.reviews) == 1

    def test_ticketless_publication_resolves_the_requests_overlay_and_host(self) -> None:
        self._allow_posting()
        selected = _FakeHost(author=_SELF)
        ambient = _FakeHost(author=_SELF)
        overlay = object()

        with (
            patch("teatree.core.overlay_loader.get_overlay", return_value=overlay) as lookup,
            patch("teatree.core.overlay_loader.infer_overlay_for_url", return_value="request-overlay"),
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=ambient),
        ):
            provider.return_value.get_code_host_for_url.return_value = selected
            publish_verdict_findings(self._verdict(verdict="merge_safe"), pr_url=_PR_URL)

        assert len(selected.notes) == 1
        assert ambient.notes == []
        lookup.assert_called_once_with("request-overlay")
        provider.return_value.get_code_host_for_url.assert_called_once_with(overlay, _PR_URL)

    def test_an_unavailable_ticket_backend_withholds_publication(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        verdict.ticket = Ticket.objects.create(overlay="review-work", issue_url=_PR_URL)
        ambient = _FakeHost(author=_SELF)

        with (
            patch("teatree.core.overlay_loader.get_overlay", return_value=object()),
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=ambient),
        ):
            provider.return_value.get_code_host_for_url.return_value = None
            with pytest.raises(FindingsPublishError, match="no code-host backend resolved"):
                publish_verdict_findings(verdict, pr_url=_PR_URL)

        assert ambient.notes == []
        assert ambient.reviews == []

    def test_an_unreadable_thread_list_refuses_rather_than_risking_a_duplicate(self) -> None:
        self._allow_posting()
        with pytest.raises(FindingsPublishError) as exc:
            publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_UnreadableHost())
        assert "refusing to risk a duplicate" in str(exc.value)

    def test_a_stalled_live_head_read_refuses_rather_than_posting_on_a_stale_head(self) -> None:
        self._allow_posting()
        host = _StalledHeadHost()

        with pytest.raises(FindingsPublishError) as exc:
            publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=host)

        assert "could not read the live head" in str(exc.value)
        assert not host.reviews

    def test_a_stalled_live_head_read_degrades_the_recorded_verdict_instead_of_escaping(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        with (
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider,
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
        ):
            provider.return_value.get_code_host_for_url.return_value = _StalledHeadHost()
            published, line = publish_on_record(verdict)

        assert not published
        assert "findings NOT posted" in line
        assert "could not read the live head" in line

    def test_no_resolvable_backend_raises_instead_of_silently_skipping(self) -> None:
        self._allow_posting()
        with patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as provider:
            provider.return_value.get_code_host_for_url.return_value = None
            with pytest.raises(FindingsPublishError) as exc:
                publish_verdict_findings(self._verdict(), pr_url=_PR_URL)
        assert "no code-host backend resolved" in str(exc.value)

    def test_an_address_bound_for_a_public_repo_is_refused_and_never_posted(self) -> None:
        seed_permitting_posture()
        address = "person" + "@" + "firm.tld"
        verdict = self._verdict([{"severity": "blocker", "summary": f"{address} in the log"}], slug="pub/repo")
        host = _FakeHost()

        with pytest.raises(OutboundLeakError):
            publish_verdict_findings(verdict, pr_url="https://gitlab.com/pub/repo/-/merge_requests/76", backend=host)
        assert not host.reviews

    def test_a_forge_refusal_is_not_reported_as_published(self) -> None:
        self._allow_posting()
        verdict = self._verdict()
        for host in (_RefusingHost(), _RaisingHost()):
            with pytest.raises(FindingsPublishError) as exc:
                publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
            assert "refused the findings review" in str(exc.value)

    def test_a_forge_refusal_spends_no_approval(self) -> None:
        seed_forbidding_posture()
        self._forge_proves_private()
        target = f"{_PRIVATE_SLUG}#76"
        OnBehalfApproval.record(target, ACTION, "owner")

        with pytest.raises(FindingsPublishError):
            publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_RefusingHost())

        assert OnBehalfApproval.objects.filter(target=target, action=ACTION, consumed_at__isnull=True).exists()
        assert not OnBehalfAudit.objects.exists()

    def test_a_partial_post_is_loud_and_audits_what_landed(self) -> None:
        seed_forbidding_posture()
        self._forge_proves_private()
        target = f"{_PRIVATE_SLUG}#76"
        OnBehalfApproval.record(target, ACTION, "owner")

        with pytest.raises(FindingsPublishError) as exc:
            publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_PartialHost())

        assert "1 of 3" in str(exc.value)
        assert OnBehalfAudit.objects.filter(target=target, action=ACTION).exists()

    def test_a_review_that_does_not_read_back_is_not_reported_as_published(self) -> None:
        self._allow_posting()
        with pytest.raises(FindingsPublishError) as exc:
            publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_VanishingHost())
        assert "does not read back" in str(exc.value)


class TestOnBehalfGate(_PublishBase):
    def test_the_shipped_default_withholds_the_post_and_names_both_ways_out(self) -> None:
        self._forge_proves_private()
        verdict = self._verdict()
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert not outcome.published
        assert not host.reviews
        assert ACTION in outcome.blocked_reason

    def test_the_block_is_reported_not_swallowed(self) -> None:
        self._forge_proves_private()
        outcome = publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost())
        assert outcome.blocked_reason
        assert not outcome.skipped_existing

    def test_a_block_on_a_colleague_pr_dms_the_findings_once(self) -> None:
        dms: list[str] = []
        self.monkeypatch.setattr("teatree.core.notify.notify_user", lambda text, **_kw: dms.append(text))
        self._forge_proves_private()

        publish_verdict_findings(self._verdict(), pr_url=_PR_URL, backend=_FakeHost())

        assert len(dms) == 1
        assert "unbounded loop" in dms[0]

    def test_a_blocked_review_writes_no_send_audit_for_any_of_its_bodies_on_any_retry(self) -> None:
        self.monkeypatch.setattr("teatree.core.notify.notify_user", lambda *_a, **_kw: None)
        seed_forbidding_posture()
        self._forge_proves_private()
        verdict = self._verdict(
            [
                {"severity": "nit", "kind": "nit", "summary": "rename x", "file": "a.py", "line": 9},
                {"severity": "nit", "kind": "nit", "summary": "rename y", "file": "b.py", "line": 2},
                {"severity": "minor", "summary": "log the retry", "file": "", "line": 0},
            ]
        )
        host = _FakeHost()

        outcomes = [publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host) for _ in range(2)]

        assert all(ACTION in outcome.blocked_reason for outcome in outcomes)
        assert not host.reviews
        assert not SendAudit.objects.filter(action=ACTION).exists()


class TestCommentChecks(_PublishBase):
    """Every body of the review passes ``review post-comment``'s checks, or the whole review is withheld, no DM."""

    @pytest.fixture(autouse=True)
    def _dms(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dms: list[str] = []
        monkeypatch.setattr("teatree.core.notify.notify_user", lambda text, **_kw: self.dms.append(text))

    def _assert_withheld(self, outcome: PublishOutcome, host: _FakeHost, check: str) -> None:
        assert not outcome.published
        assert not host.reviews
        assert check in outcome.blocked_reason
        assert not self.dms

    def test_several_anchored_findings_are_posted_one_per_inline_comment(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [
                {"severity": "nit", "kind": "nit", "summary": "rename x", "file": "a.py", "line": 9},
                {"severity": "nit", "kind": "nit", "summary": "rename y", "file": "b.py", "line": 2},
            ],
            verdict="merge_safe",
        )
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert outcome.published
        assert [(c.path, c.line) for c in host.reviews[0].comments] == [("a.py", 9), ("b.py", 2)]

    def test_an_unbacked_claim_withholds_the_whole_review_naming_the_line(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        verdict = self._verdict(
            [
                {"severity": "major", "summary": "the retry helper is missing", "file": "a.py", "line": 3},
                {"severity": "nit", "kind": "nit", "summary": "rename y", "file": "b.py", "line": 2},
            ]
        )
        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)
        self._assert_withheld(outcome, host, "the comment on a.py:3 — unbacked claim")

    def test_a_stakeholder_handle_is_withheld(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        outcome = publish_verdict_findings(
            self._verdict([{"severity": "nit", "kind": "nit", "summary": "@bob flagged this loop"}]),
            pr_url=_PR_URL,
            backend=host,
        )
        self._assert_withheld(outcome, host, "comment bloat")

    def test_an_over_cap_body_is_withheld(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        outcome = publish_verdict_findings(
            self._verdict([{"severity": "nit", "kind": "nit", "summary": _LONG_SUMMARY}]), pr_url=_PR_URL, backend=host
        )
        self._assert_withheld(outcome, host, "colleague prose cap")

    def test_a_clean_review_is_submitted_once_and_audited(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [{"severity": "nit", "kind": "nit", "summary": "rename x", "file": "a.py", "line": 9}], verdict="merge_safe"
        )
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert outcome.published
        assert len(host.reviews) == 1
        assert SendAudit.objects.exists()
        assert not self.dms

    def test_a_withheld_review_spends_no_approval_and_writes_no_send_audit(self) -> None:
        seed_forbidding_posture()
        self._forge_proves_private()
        target = f"{_PRIVATE_SLUG}#76"
        OnBehalfApproval.record(target, ACTION, "owner")
        host = _FakeHost()

        outcome = publish_verdict_findings(
            self._verdict([{"severity": "major", "summary": "the retry helper is missing"}]),
            pr_url=_PR_URL,
            backend=host,
        )

        assert "unbacked claim" in outcome.blocked_reason
        assert not host.reviews
        assert OnBehalfApproval.objects.filter(target=target, action=ACTION, consumed_at__isnull=True).exists()
        assert not SendAudit.objects.exists()

    def test_a_three_paragraph_summary_is_posted_because_the_marker_is_not_counted(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [{"severity": "minor", "kind": "nit", "summary": "log the retry\n\nwith its count\n\nand cause"}]
        )
        host = _FakeHost()

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert outcome.published
        assert host.reviews[0].body.count("\n\n") == 2


class TestTodoAnchor(_PublishBase):
    """A blocker-shaped inline finding next to the author's own TODO is work they deferred — withheld, no DM."""

    @pytest.fixture(autouse=True)
    def _dms(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dms: list[str] = []
        monkeypatch.setattr("teatree.core.notify.notify_user", lambda text, **_kw: self.dms.append(text))

    def test_a_blocker_on_the_authors_todo_withholds_the_review_naming_the_line(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        host.patches = {"a.py": _TODO_DIFF}
        verdict = self._verdict(
            [{"severity": "major", "summary": "this loop must be bounded", "file": "a.py", "line": 11}]
        )

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert not host.reviews
        assert "the comment on a.py:11 — TODO-anchored blocker: line 12" in outcome.blocked_reason
        assert not self.dms

    def test_a_blocker_on_a_file_whose_patch_the_forge_omitted_is_withheld(self) -> None:
        self._allow_posting()
        host = _OmittedPatchHost()
        verdict = self._verdict(
            [{"severity": "major", "summary": "this loop must be bounded", "file": "a.py", "line": 11}]
        )

        outcome = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert not host.reviews
        assert "the comment on a.py:11 — TODO anchor unreadable" in outcome.blocked_reason
        assert not self.dms

    def test_findings_that_read_as_no_blocker_never_read_the_diff(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        verdict = self._verdict(
            [{"severity": "nit", "kind": "nit", "summary": "rename the loop", "file": "a.py", "line": 12}]
        )

        assert publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host).published
        assert host.diff_reads == 0

    def test_an_unreadable_diff_refuses_rather_than_skipping_the_check(self) -> None:
        self._allow_posting()
        host = _UnreadableDiffHost()
        verdict = self._verdict(
            [{"severity": "major", "summary": "this loop must be bounded", "file": "a.py", "line": 11}]
        )

        with pytest.raises(FindingsPublishError) as exc:
            publish_verdict_findings(verdict, pr_url=_PR_URL, backend=host)

        assert "could not read the diff" in str(exc.value)
        assert not host.reviews


class TestAColleagueReadsOnlyNewPointsOnAnOpenMr(_PublishBase):
    _BLOCKER: ClassVar[dict[str, object]] = {
        "severity": "blocker",
        "summary": "unbounded loop",
        "file": "a.py",
        "line": 9,
    }

    def test_a_note_about_the_review_venue_is_never_posted(self) -> None:
        self._allow_posting()
        venue = {"severity": "low", "kind": "note", "summary": "db:5432 refuses the test credentials"}
        run = {"severity": "low", "summary": "the run was refused", "file": "a.py", "line": 1, "basis": "venue_limit"}
        host = _FakeHost()

        outcome = publish_verdict_findings(self._verdict([venue, run]), pr_url=_PR_URL, backend=host)

        assert host.reviews == []
        assert "nothing to publish" in outcome.note

    @staticmethod
    def _thread(*, author: str, resolved: bool) -> RawAPIDict:
        note = {"body": "Blocker: Unbounded  loop", "path": "a.py", "line": 3, "author": {"username": author}}
        return {"id": "t1", "isResolved": resolved, "notes": [note]}

    def test_a_blocker_our_open_thread_carries_on_another_head_is_not_posted_again(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        host.threads = [self._thread(author=_SELF, resolved=False)]

        outcome = publish_verdict_findings(self._verdict([self._BLOCKER]), pr_url=_PR_URL, backend=host)

        assert host.reviews == []
        assert outcome.skipped_existing
        assert "1 finding(s) already on" in outcome.note

    def test_a_blocker_is_posted_again_over_an_answered_thread_or_a_colleagues_closed_one(self) -> None:
        self._allow_posting()
        threads = (self._thread(author=_SELF, resolved=True), self._thread(author=_COLLEAGUE, resolved=True))
        for sha, thread in zip(("c" * 40, "d" * 40), threads, strict=True):
            host = _FakeHost(live_head=sha)
            host.threads = [thread]

            outcome = publish_verdict_findings(self._verdict([self._BLOCKER], sha=sha), pr_url=_PR_URL, backend=host)

            assert outcome.published
            assert len(host.reviews) == 1

    def test_a_point_a_colleagues_open_thread_already_says_is_not_posted_again(self) -> None:
        self._allow_posting()
        host = _FakeHost(live_head="e" * 40)
        host.threads = [self._thread(author=_COLLEAGUE, resolved=False)]

        outcome = publish_verdict_findings(self._verdict([self._BLOCKER], sha="e" * 40), pr_url=_PR_URL, backend=host)

        assert not outcome.published
        assert outcome.skipped_existing
        assert host.reviews == []

    def test_nothing_is_posted_on_a_merged_mr(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        host.open_state = PrOpenState.MERGED

        outcome = publish_verdict_findings(self._verdict([self._BLOCKER]), pr_url=_PR_URL, backend=host)

        assert host.reviews == []
        assert "is merged, not open" in outcome.blocked_reason

    def test_nothing_is_posted_on_an_mr_whose_state_cannot_be_read(self) -> None:
        self._allow_posting()
        host = _FakeHost()
        host.open_state = PrOpenState.UNKNOWN

        outcome = publish_verdict_findings(self._verdict([self._BLOCKER]), pr_url=_PR_URL, backend=host)

        assert host.reviews == []
        assert "could not be read" in outcome.blocked_reason


_BOUNDED = {"severity": "major", "summary": "this loop must be bounded", "file": "a.py", "line": 11}
_BACKED = {
    "severity": "major",
    "kind": "blocking",
    "basis": "executed",
    "summary": "The retry reads a branch the target repository has never had.",
    "file": "a.py",
    "line": 10,
    "reproduction": "forge read of the branch -> HTTP 404",
}
_NIT = {"severity": "low", "kind": "nit", "summary": "Rename the helper.", "file": "a.py", "line": 10}


class TestTheCheckBeforeRecordingIsTheCheckAtPublish(_PublishBase):
    """What the recorder refuses and what the publisher withholds is one function over the same diff and rows."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_PR_URL, overlay="t3-teatree", role=Ticket.Role.REVIEWER)
        self.host = _FakeHost()
        self.enterContext(
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=self.host)
        )
        self.enterContext(
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL)
        )

    def test_a_blocker_on_the_authors_todo_is_refused_before_recording_with_the_publish_reason(self) -> None:
        self._allow_posting()
        self.host.patches = {"a.py": _TODO_DIFF}

        before = unpostable_blocker_refusal(self.ticket, [_BOUNDED], pr_url=_PR_URL)
        at_publish = publish_verdict_findings(self._verdict([_BOUNDED]), pr_url=_PR_URL, backend=self.host)

        assert "TODO-anchored blocker: line 12" in before
        assert before.startswith(at_publish.blocked_reason)
        assert not self.host.reviews

    def test_a_finding_naming_the_machinery_reaches_the_decision_model_only_on_his_own_repository(self) -> None:
        register_owner_aliases("acme")
        named = {**_BOUNDED, "summary": "this loop is unbounded, as the review bot found"}
        for pr_url, read in ((_PR_URL, []), ("https://gitlab.com/acme/widgets/-/merge_requests/7", ["jargon"])):
            with self.subTest(pr_url), DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
                refusal = unpostable_blocker_refusal(self.ticket, [named], pr_url=pr_url)

            assert "names the machinery" in refusal
            assert ["jargon" if "[[review bot]]" in body["state"] else "other" for body in model.bodies] == read

    def test_a_blocker_on_a_file_whose_patch_the_forge_omitted_is_refused_before_recording(self) -> None:
        self.host = _OmittedPatchHost()
        with patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=self.host):
            refusal = unpostable_blocker_refusal(self.ticket, [_BOUNDED], pr_url=_PR_URL)
        assert "TODO anchor unreadable" in refusal
        assert is_environmental(classify_failure(refusal))

    def test_a_plainly_worded_blocker_needs_a_readable_patch_at_its_cited_path(self) -> None:
        self._allow_posting()
        finding = {**_BOUNDED, "kind": "blocking", "summary": "The retry loop runs indefinitely."}
        verdict = self._verdict([finding])
        for patches in ({}, {"a.py": None}, {"a.py": ""}):
            with self.subTest(patches=patches), patch.object(self.host, "get_pr_file_diffs", return_value=patches):
                before = unpostable_blocker_refusal(self.ticket, [finding], pr_url=_PR_URL)
                at_publish = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=self.host)

                assert "the comment on a.py:11 — TODO anchor unreadable" in before
                assert at_publish.blocked_reason == before
                assert is_environmental(classify_failure(before))
                assert not self.host.reviews

    def test_a_description_row_with_a_word_the_screen_refuses_never_sends_the_review_back(self) -> None:
        row = {**_PLAN_ROW, "basis": "description_row", "summary": "Criterion: the MR description names the AI banner."}

        assert unpostable_blocker_refusal(self.ticket, [row], pr_url=_PR_URL) == ""

    def test_a_blocker_on_a_file_the_read_diff_does_not_carry_is_left_to_the_content_check(self) -> None:
        finding = {**_BOUNDED, "kind": "blocking", "summary": "The retry loop runs indefinitely."}
        with patch.object(self.host, "get_pr_file_diffs", return_value={"b.py": "@@ -1 +1 @@\n-a\n+b\n"}):
            assert unpostable_blocker_refusal(self.ticket, [finding], pr_url=_PR_URL) == ""

    def test_plain_wording_does_not_exempt_a_structured_blocker_from_the_todo_check(self) -> None:
        self._allow_posting()
        self.host.patches = {"a.py": _TODO_DIFF}
        finding = {**_BOUNDED, "kind": "blocking", "summary": "The retry loop runs indefinitely."}

        before = unpostable_blocker_refusal(self.ticket, [finding], pr_url=_PR_URL)
        at_publish = publish_verdict_findings(self._verdict([finding]), pr_url=_PR_URL, backend=self.host)

        assert "TODO-anchored blocker: line 12" in before
        assert before.startswith(at_publish.blocked_reason)
        assert not self.host.reviews

    def test_a_blocker_beside_a_nit_passes_both_and_the_nit_stays_out_of_its_review(self) -> None:
        self._allow_posting()
        verdict = self._verdict([_BACKED, _NIT])

        before = unpostable_blocker_refusal(self.ticket, [_BACKED, _NIT], pr_url=_PR_URL)
        retry_hold_findings(self.ticket, verdict)

        assert before == ""
        self.ticket.refresh_from_db()
        assert self.ticket.extra["findings_publication"][_SHA]["published"], self.ticket.extra
        assert [[c.body for c in review.comments] for review in self.host.reviews] == [
            ["The retry reads a branch the target repository has never had."]
        ]

    def test_the_retry_does_not_post_again_a_blocker_the_author_resolved_and_a_new_review_does(self) -> None:
        self._allow_posting()
        answered = {"body": "Blocker: the retry is unbounded", "author": {"username": _SELF}, "resolved": True}
        self.host.threads = [{"id": "t0", "notes": [{**answered, "path": "a.py", "line": 10}]}]
        verdict = self._verdict(
            [{"severity": "major", "summary": "the retry is unbounded", "file": "a.py", "line": 10}]
        )

        retry_hold_findings(self.ticket, verdict)
        assert not self.host.reviews

        assert publish_verdict_findings(verdict, pr_url=_PR_URL, backend=self.host).published

    def test_a_diff_that_cannot_be_read_for_the_check_sends_the_review_back(self) -> None:
        with patch.object(self.host, "get_pr_file_diffs", side_effect=RuntimeError("forge unreachable")):
            refusal = unpostable_blocker_refusal(self.ticket, [_BOUNDED], pr_url=_PR_URL)

        assert "could not read the diff" in refusal
        assert is_environmental(classify_failure(refusal))

    def test_all_blockers_in_preparation_use_one_forge_diff(self) -> None:
        refusal = unpostable_blocker_refusal(self.ticket, [_BACKED, {**_BACKED, "file": "b.py"}], pr_url=_PR_URL)

        assert refusal == ""
        assert self.host.diff_reads == 1

    def test_a_nit_or_a_machine_note_with_the_blockers_words_does_not_stop_the_blocker(self) -> None:
        self._allow_posting()
        ours = {"username": _SELF}
        self.host.threads = [
            {"id": "n", "notes": [{"body": "- `a.py`: Nit: the rollback is skipped", "author": ours}]},
            {
                "id": "m",
                "notes": [{"body": "<!-- factory-merge-gates -->\n- Blocker: the rollback is skipped", "author": ours}],
            },
        ]
        verdict = self._verdict(
            [{"severity": "major", "summary": "the rollback is skipped", "file": "a.py", "line": 10}]
        )

        assert publish_verdict_findings(verdict, pr_url=_PR_URL, backend=self.host).published
        assert [c.body for c in self.host.reviews[0].comments] == ["the rollback is skipped"]

    def test_a_review_whose_text_was_redacted_on_the_way_out_is_not_posted_again(self) -> None:
        self._allow_posting()
        verdict = self._verdict(
            [{"severity": "major", "summary": "the rollback is skipped", "file": "a.py", "line": 10}]
        )
        publish_verdict_findings(verdict, pr_url=_PR_URL, backend=self.host)
        for thread in self.host.threads:
            thread["notes"][0]["body"] = thread["notes"][0]["body"].replace("the rollback is skipped", "[redacted]")

        second = publish_verdict_findings(verdict, pr_url=_PR_URL, backend=self.host)

        assert second.skipped_existing
        assert len(self.host.reviews) == 1

    def test_a_wording_refusal_recorded_at_publish_is_not_retried(self) -> None:
        self._allow_posting()
        verdict = self._verdict([_BOUNDED])
        self.ticket.extra = {"findings_publication": {_SHA: {"published": False, "note": "comment check — refused"}}}
        self.ticket.save()

        retry_hold_findings(self.ticket, verdict)

        assert self.host.diff_reads == 0
        assert not self.host.reviews

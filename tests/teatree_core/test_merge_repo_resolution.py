"""`ticket merge` must resolve the real owner/repo.

`MergeClear.slug` is a *workstream* slug (e.g. ``statusline-stale-wakeup``),
not an ``owner/repo``. Before, every forge call in
``merge.execution`` passed ``clear.slug`` as the project, so a production
CLEAR issued via ``t3 teatree ticket clear 866 statusline-stale-wakeup …``
read a project named ``statusline-stale-wakeup`` that does not exist, ``CodeHostQuery.live_head_sha``
returned ``""``, and §17.4.3 step 2 raise the opaque "could not resolve the
live head SHA". The sanctioned path could issue a CLEAR but never complete
a merge.

These tests pin: a workstream-slug CLEAR resolves the real repo from the
active overlay's primary clone git remote, so the forge is addressed with the
correct project; and an unresolvable repo fails closed with an
actionable message, not the opaque live-head escalation.
"""

from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import pytest
from django.test import TestCase

from teatree.core.gates.merge_evidence_gate import audit_pr_ref
from teatree.core.merge import (
    _GIT_BRANCH_PREFIXES,
    MergePreconditionError,
    merge_ticket_pr,
    pr_slug_resolution,
    resolve_pr_repo_slug,
)
from teatree.core.models import MergeClear, PullRequest, Ticket
from teatree.core.overlay_loader import get_all_overlays
from tests._gitlab_merge_stub import RepoKeyedGitLabClient, patch_gitlab
from tests._merges_without_e2e import merging_without_e2e
from tests._overlay_hooks import StubOverlay
from tests.factories import MergeAuditFactory, waive_rubric
from tests.teatree_core.conftest import record_merge_prerequisites_for_test, seed_merge_safe_verdict

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # Public-repo author gate — exercised by test_merge_execution_author_gate;
    # these pre-date it and target other concerns, so it is a no-op here.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


_SHA = "a" * 40


def _workstream_clear(ticket: Ticket) -> MergeClear:
    """A CLEAR exactly as `t3 teatree ticket clear` issues it in production."""
    record_merge_prerequisites_for_test(ticket, _SHA)
    PullRequest.objects.create(
        ticket=ticket,
        overlay=ticket.overlay,
        url="https://gitlab.com/souliane/teatree/-/merge_requests/866",
        repo="souliane/teatree",
        iid="866",
    )
    return MergeClear.objects.create(
        ticket=ticket,
        pr_id=866,
        slug="statusline-stale-wakeup",
        reviewed_sha=_SHA,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
        host_kind="gitlab",
    )


class TestResolvePrRepoSlug(TestCase):
    def test_owner_repo_shaped_slug_passes_through(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=1,
            slug="souliane/teatree",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_workstream_slug_resolves_repo_from_clone_remote(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _workstream_clear(ticket)

        with patch(
            "teatree.core.merge.pr_slug_resolution._project_repo_slug",
            return_value="souliane/teatree",
        ):
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_a_nested_group_slug_with_no_recorded_repo_resolves_to_itself_not_the_clone_origin(self) -> None:
        nested = "example-group/tooling/example-factory"
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://github.com/souliane/teatree/issues/5",
        )
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=530,
            slug=nested,
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
            host_kind="gitlab",
        )
        audit = MergeAuditFactory(clear=clear, repo_slug="")

        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            assert audit_pr_ref(audit).slug == nested

    def test_unresolvable_repo_fails_closed_with_actionable_message(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _workstream_clear(ticket)

        with (
            patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value=""),
            pytest.raises(MergePreconditionError, match="could not resolve the repo"),
        ):
            resolve_pr_repo_slug(clear)


class TestMergeUsesResolvedRepo(TestCase):
    def test_workstream_slug_merge_calls_the_forge_with_the_real_repo(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _workstream_clear(ticket)
        # The workstream slug resolves to the clone-origin repo; seed the verdict there.
        seed_merge_safe_verdict(slug="souliane/teatree", pr_id=clear.pr_id, sha=clear.reviewed_sha)
        forge = RepoKeyedGitLabClient({"souliane/teatree": _SHA}, other_sha="")

        with (
            patch_gitlab(forge),
            patch(
                "teatree.core.merge.pr_slug_resolution._project_repo_slug",
                return_value="souliane/teatree",
            ),
        ):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert outcome.merged_sha
        assert not [call for call in forge.calls if "statusline-stale-wakeup" in call]
        assert forge.merge_endpoints() == [f"projects/{quote('souliane/teatree', safe='')}/merge_requests/866/merge"]

    def test_workstream_slug_unresolvable_repo_is_actionable_not_opaque(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = _workstream_clear(ticket)

        with (
            patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value=""),
            pytest.raises(MergePreconditionError) as exc,
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        message = str(exc.value)
        assert "could not resolve the repo" in message
        assert "could not resolve the live head" not in message


class TestOverlayRepoDiffersFromCloneOrigin(TestCase):
    """An overlay's repo differs from the ``t3`` clone origin.

    A sanctioned ``ticket merge`` for a PR in a downstream overlay repo
    (here ``downstream-org/downstream-overlay#139``) must bind the
    live-head check to that repo — the repo the ticket's PR belongs to —
    NOT to ``teatree`` (the running clone's ``origin``). Before, the live-head lookup resolved the
    clone-origin same-numbered PR
    (an unrelated ```` whose head differs), so the
    SHA-bind precondition saw "head moved" and every downstream-overlay
    sanctioned merge was blocked.

    The concrete repo name is not load-bearing — any ``owner/repo`` that
    is not the clone origin reproduces the bug; a neutral placeholder is
    used so core/tests stay overlay-agnostic (BLUEPRINT § 1).

    Only the GitLab HTTP client (the network boundary) is stubbed; the
    repo resolution runs through real teatree code against a real
    ``Ticket`` row.
    """

    _OVERLAY_REPO = "downstream-org/downstream-overlay"
    _OVERLAY_SHA = "5" * 40  # overlay repo PR #139 head == reviewed SHA
    _ORIGIN_SHA = "6" * 40  # unrelated clone-origin PR #139 head (moved-on)

    def _overlay_clear(self) -> MergeClear:
        ticket = Ticket.objects.create(
            overlay="downstream",
            issue_url=f"https://gitlab.com/{self._OVERLAY_REPO}/-/issues/139",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        record_merge_prerequisites_for_test(ticket, self._OVERLAY_SHA)
        PullRequest.objects.create(
            ticket=ticket,
            overlay=ticket.overlay,
            url=f"https://gitlab.com/{self._OVERLAY_REPO}/-/merge_requests/139",
            repo=self._OVERLAY_REPO,
            iid="139",
        )
        return MergeClear.objects.create(
            ticket=ticket,
            pr_id=139,
            slug="overlay-repo-differs-from-clone-origin",
            reviewed_sha=self._OVERLAY_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

    def _forge(self) -> RepoKeyedGitLabClient:
        return RepoKeyedGitLabClient({self._OVERLAY_REPO: self._OVERLAY_SHA}, other_sha=self._ORIGIN_SHA)

    def test_sha_bind_precondition_passes_against_overlay_repo(self) -> None:
        self.enterContext(merging_without_e2e())
        registry = {**get_all_overlays(), "downstream": StubOverlay()}
        self.enterContext(patch("teatree.core.overlay_loader._discover_overlays", return_value=registry))
        clear = self._overlay_clear()
        # The merge resolves to the overlay repo; seed the verdict there.
        seed_merge_safe_verdict(slug=self._OVERLAY_REPO, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        forge = self._forge()

        with (
            patch_gitlab(forge),
            patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"),
        ):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert outcome.merged_sha
        assert forge.merge_endpoints() == [f"projects/{quote(self._OVERLAY_REPO, safe='')}/merge_requests/139/merge"]
        clone_origin_calls = [call for call in forge.calls if "souliane" in call]
        assert not clone_origin_calls, f"the merge read the clone origin, not the overlay repo: {clone_origin_calls}"

    def test_resolve_pr_repo_slug_prefers_ticket_issue_url_over_clone_origin(self) -> None:
        clear = self._overlay_clear()

        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            assert resolve_pr_repo_slug(clear) == self._OVERLAY_REPO

    def test_ticketless_clear_falls_through_to_clone_origin(self) -> None:
        """A CLEAR with no ticket keeps the clone-origin behaviour."""
        clear = MergeClear.objects.create(
            ticket=None,
            pr_id=139,
            slug="overlay-repo-differs-from-clone-origin",
            reviewed_sha=self._OVERLAY_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_clear_with_blank_issue_url_falls_through_to_clone_origin(self) -> None:
        """A ticket with no issue_url keeps the clone-origin behaviour."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=139,
            slug="overlay-repo-differs-from-clone-origin",
            reviewed_sha=self._OVERLAY_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_clear_with_an_unrecognised_issue_url_falls_through_to_clone_origin(self) -> None:
        """A ticket whose issue_url is unparsable falls back, not crash."""
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url="https://example.invalid/not-an-issue",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=139,
            slug="overlay-repo-differs-from-clone-origin",
            reviewed_sha=self._OVERLAY_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

        with patch("teatree.core.merge.pr_slug_resolution._project_repo_slug", return_value="souliane/teatree"):
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"


class TestProjectRepoSlugHelper(TestCase):
    def test_project_repo_slug_uses_project_root_git_remote(self) -> None:
        with (
            patch(
                "teatree.core.merge.pr_slug_resolution.find_project_root",
                return_value=Path("/clone/teatree"),
            ),
            patch(
                "teatree.core.merge.pr_slug_resolution.git.remote_slug",
                return_value="souliane/teatree",
            ) as remote_slug,
        ):
            assert pr_slug_resolution._project_repo_slug() == "souliane/teatree"
        remote_slug.assert_called_once_with(repo="/clone/teatree")

    def test_project_repo_slug_empty_when_no_project_root(self) -> None:
        with patch("teatree.core.merge.pr_slug_resolution.find_project_root", return_value=None):
            assert pr_slug_resolution._project_repo_slug() == ""


class TestGitBranchPrefixSlugNotMistakenAsOwnerRepo(TestCase):
    """Git-branch-shaped slugs must not short-circuit repo resolution.

    Before this fix ``_looks_like_owner_repo`` returned True for any string
    containing a single ``/``, so a CLEAR carrying a branch name like
    ``fix/review-cli-django-bootstrap`` was treated as
    ``owner=fix / repo=review-cli-django-bootstrap`` — bypassing the
    ticket-issue-url and clone-origin fallbacks that would have returned
    the real repo ``teatree``. The result was the opaque
    "could not resolve the live head SHA" escalation on every §17.4 merge
    whose CLEAR slug happened to be the git branch name.

    A real owner cannot be one of the standard git-branch
    namespaces (``fix``, ``feat``, ``feature``, ``chore``, ``docs``,
    ``bugfix``, ``hotfix``, ``release``, ``refactor``, ``test``, ``ci``,
    ``build``, ``perf``, ``style``) or the user's personal workflow
    prefixes (``ac``, ``wip``, ``dev``, ``tmp``), so any slug whose first
    path segment matches that set (case-insensitive) is a branch name,
    not an ``owner/repo``. The covered set is sourced from
    :data:`_GIT_BRANCH_PREFIXES` so adding a new prefix to the production
    frozenset automatically extends this test's coverage.
    """

    _BRANCH_SLUG = "fix/review-cli-django-bootstrap"

    def _branch_slug_clear(self, slug: str, pr_id: int = 1004) -> MergeClear:
        """A CLEAR whose ``slug`` is the git branch name.

        ``pr_id`` is used both as the PR number and to derive a unique
        ``issue_url`` so callers iterating over many slugs in subTests don't
        hit the ``issue_url`` UNIQUE constraint between iterations.
        """
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=f"https://gitlab.com/souliane/teatree/-/issues/{pr_id}",
            state=Ticket.State.REVIEW_REQUESTED,
        )
        return MergeClear.objects.create(
            ticket=ticket,
            pr_id=pr_id,
            slug=slug,
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )

    def test_fix_prefixed_branch_slug_resolves_real_repo_not_itself(self) -> None:
        clear = self._branch_slug_clear(self._BRANCH_SLUG)

        with patch(
            "teatree.core.merge.pr_slug_resolution._project_repo_slug",
            return_value="souliane/teatree",
        ):
            resolved = resolve_pr_repo_slug(clear)

        assert resolved == "souliane/teatree", (
            f"branch-shaped slug {self._BRANCH_SLUG!r} must not be parsed as owner/repo; got {resolved!r}"
        )

    def test_every_common_git_branch_prefix_falls_through_to_real_repo(self) -> None:
        """All standard git-branch namespaces must fall through to the real repo.

        Parameterised in one test (rather than ``pytest.mark.parametrize``)
        because ``django.test.TestCase`` doesn't compose with pytest
        parametrize cleanly — but each case carries its own subTest label
        so failures point at the offending prefix.

        Sources the prefix set directly from
        :data:`_GIT_BRANCH_PREFIXES` so adding a new entry to the
        production frozenset automatically extends this test's coverage —
        no parallel hardcoded tuple to drift.
        """
        for index, prefix in enumerate(sorted(_GIT_BRANCH_PREFIXES)):
            with self.subTest(prefix=prefix):
                slug = f"{prefix}/some-workstream-name"
                # Each subTest needs a fresh ticket+CLEAR; offset pr_id to keep
                # the per-ticket UNIQUE issue_url constraint satisfied.
                clear = self._branch_slug_clear(slug, pr_id=2000 + index)
                with patch(
                    "teatree.core.merge.pr_slug_resolution._project_repo_slug",
                    return_value="souliane/teatree",
                ):
                    assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_user_workflow_prefixes_are_covered(self) -> None:
        """Personal-workflow prefixes must be in the rejected set.

        ``ac/`` (a personal branch prefix) and ``wip/``/``dev/``/``tmp/`` are
        prefixes a user's branches carry — when missing from
        :data:`_GIT_BRANCH_PREFIXES` a CLEAR whose slug is the branch name
        (e.g. ``ac/cli-bundle-…``) was misparsed as ``owner=ac``, breaking
        the §17.4 merge with the opaque "could not resolve the live head"
        error. Pin them explicitly so a future refactor that "cleans up
        non-standard" prefixes from the frozenset cannot regress this.
        """
        for prefix in ("ac", "wip", "dev", "tmp"):
            with self.subTest(prefix=prefix):
                assert prefix in _GIT_BRANCH_PREFIXES

    def test_uppercase_branch_prefix_also_rejected(self) -> None:
        """Branch-prefix detection is case-insensitive — ``Fix/X`` is still a branch."""
        clear = self._branch_slug_clear("Fix/Some-Branch")

        with patch(
            "teatree.core.merge.pr_slug_resolution._project_repo_slug",
            return_value="souliane/teatree",
        ):
            assert resolve_pr_repo_slug(clear) == "souliane/teatree"

    def test_non_branch_owner_repo_still_passes_through(self) -> None:
        """Regression guard: tightening must not break legitimate ``owner/repo`` slugs.

        ``teatree`` is a real owner, not a branch prefix,
        so it must still short-circuit straight through ``_looks_like_owner_repo``.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        waive_rubric(ticket)  # the rubric gate runs at the merge chokepoint
        clear = MergeClear.objects.create(
            ticket=ticket,
            pr_id=1,
            slug="downstream-org/downstream-overlay",
            reviewed_sha=_SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        assert resolve_pr_repo_slug(clear) == "downstream-org/downstream-overlay"

"""GitLab transport for the §17.4 keystone merge (sibling of test_merge_execution.py).

The §17.4.3 live-forge reads (:meth:`CodeHostQuery.live_head_sha`,
:meth:`CodeHostQuery.pr_draft_state`, :meth:`CodeHostQuery.required_checks_status`)
and ``execute_bound_merge`` originally hardcoded ``gh pr view`` / ``gh api``,
which left GitLab MRs unreachable through the sanctioned path. These
tests assert that each read dispatches by code-host kind (carried on the
:class:`PrRef`'s ``host_kind``) and invokes the equivalent GitLab REST call.

Only the unstoppable external — the forge HTTP call — is stubbed; every teatree
model / FSM / DB write is real. The GitLab side is the httpx
``GitLabAPI`` client, not the ``glab`` binary the deploy image never installs.
"""

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.core.backend_protocols import DraftState
from teatree.core.merge import (
    CodeHostQuery,
    MergeHeadMovedError,
    MergeOutcome,
    MergePreconditionError,
    execute_bound_merge,
    merge_ticket_pr,
    resolve_host_kind,
)
from teatree.core.merge.authorization import assert_merge_provenance_trusted as real_provenance_gate
from teatree.core.merge.execution import assert_ci_not_failed, assert_not_draft
from teatree.core.modelkit.forge_readability import REFUSING_CHECK_VERDICTS
from teatree.core.models import MergeAudit, MergeClear, OperatorIdentity, Ticket
from teatree.utils.pr_ref import PrRef
from tests._gitlab_merge_stub import (
    GITLAB_ISSUE_URL,
    GITLAB_SLUG,
    MR_TITLE,
    PR_IID,
    PROJECT_ID,
    SHA,
    FailingGitLabClient,
    GitLabApiStub,
    PipelinesGitLabClient,
    ScriptedMergeGitLabClient,
    gitlab_response,
    patch_gitlab,
)
from tests._merges_without_e2e import merging_without_e2e
from tests._scoped_sleep import sleep_recorded
from tests.factories import waive_rubric
from tests.teatree_backends._gitlab_wire import GitLabWire
from tests.teatree_core.conftest import (
    record_merge_prerequisites_for_test,
    record_owned_pr_for_test,
    seed_merge_safe_verdict,
)

_DRAFT_PROBE = "teatree.backends.gitlab.client.GitLabCodeHost.fetch_pr_draft_state"


@contextmanager
def _http_draft_state(state: DraftState) -> Generator[None]:
    """Script the HTTP-transport draft probe (the one read that is not ``glab``)."""
    with patch(_DRAFT_PROBE, return_value=state):
        yield


@pytest.fixture(autouse=True)
def _draft_probe_answers_non_draft() -> Iterator[None]:
    """Default the HTTP draft probe to a CONFIRMED non-draft MR.

    The step-4 gate now holds on an unreadable draft flag, and these cases stub
    only ``glab`` — without a scripted HTTP answer every keystone flow here would
    refuse on the draft probe rather than on the behaviour under test.
    """
    with _http_draft_state(DraftState.NOT_DRAFT):
        yield


def _gitlab_query() -> CodeHostQuery:
    """A ``CodeHostQuery`` bound to the GitLab test MR (the transport under test)."""
    return CodeHostQuery.for_ref(PrRef(slug=GITLAB_SLUG, pr_id=PR_IID, host_kind="gitlab"))


# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # Public-repo author gate — exercised by test_merge_execution_author_gate;
    # these GitLab transport tests pre-date it, so it is a no-op here.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


_GITLAB_SELF_HOSTED_URL = "https://gitlab.example.com/acme/widget/-/issues/120"


def _clear(ticket: Ticket, **overrides: object) -> MergeClear:
    # The rubric done-gate runs at this chokepoint; the real path has an independent
    # verifier grade the rubric, so the audited bypass stands in (cf. _seed_sibling_verdict).
    waive_rubric(ticket)
    defaults: dict[str, object] = {
        "ticket": ticket,
        "pr_id": PR_IID,
        "slug": GITLAB_SLUG,
        "reviewed_sha": SHA,
        "reviewer_identity": "cold-reviewer",
        "gh_verify_result": MergeClear.VerifyResult.GREEN,
        "blast_class": MergeClear.BlastClass.DOCS,
    }
    defaults.update(overrides)
    clear = MergeClear.objects.create(**defaults)
    record_merge_prerequisites_for_test(ticket, clear.reviewed_sha)
    return clear


def _merge_at(expected_head_oid: str) -> str:
    return execute_bound_merge(
        ref=PrRef(slug=GITLAB_SLUG, pr_id=PR_IID, host_kind="gitlab"),
        expected_head_oid=expected_head_oid,
    )


def _make_ticket(*, gitlab: bool = True) -> Ticket:
    return Ticket.objects.create(
        overlay="t3-teatree",
        state=Ticket.State.REVIEW_REQUESTED,
        issue_url=GITLAB_ISSUE_URL if gitlab else "https://github.com/souliane/teatree/issues/1",
    )


class TestFetchLiveHeadShaGitLab(TestCase):
    def test_uses_the_mr_rest_endpoint(self) -> None:
        stub = GitLabApiStub(sha=SHA)
        with patch_gitlab(stub):
            result = _gitlab_query().live_head_sha()
        assert result == SHA
        # The URL-encoded project slug must appear in the API path.
        assert f"projects/acme%2Fwidget/merge_requests/{PR_IID}" in stub.calls, (
            f"expected the encoded MR endpoint, got {stub.calls}"
        )

    def test_returns_empty_on_failure(self) -> None:
        # ``live_head_sha`` normalises the UNREADABLE sentinel back to ``""`` so every
        # fail-closed gate keeps refusing on a falsy sha; ``live_head_read`` is the one
        # surface that reveals which of the two happened.
        with patch_gitlab(FailingGitLabClient()):
            assert _gitlab_query().live_head_sha() == ""
            assert _gitlab_query().live_head_read().unreadable

    def test_returns_empty_on_malformed_json(self) -> None:
        class _Bad(GitLabApiStub):
            def get_json(self, endpoint: str) -> object:
                message = "Expecting property name"
                raise json.JSONDecodeError(message, "{not json", 1)

        with patch_gitlab(_Bad()):
            assert _gitlab_query().live_head_sha() == ""


class TestFetchRequiredChecksGitLab(TestCase):
    def test_pipeline_success_maps_to_green(self) -> None:
        with patch_gitlab(GitLabApiStub(pipeline_status="success")):
            assert _gitlab_query().required_checks_status() == "green"

    def test_pipeline_running_maps_to_pending(self) -> None:
        with patch_gitlab(GitLabApiStub(pipeline_status="running")):
            assert _gitlab_query().required_checks_status() == "pending"

    def test_pipeline_failed_maps_to_failed(self) -> None:
        with patch_gitlab(GitLabApiStub(pipeline_status="failed")):
            assert _gitlab_query().required_checks_status() == "failed"

    def test_no_pipeline_is_pending(self) -> None:
        with patch_gitlab(PipelinesGitLabClient([])):
            # No pipeline ran => NOT proof the required jobs passed => pending (fail
            # closed): an empty pipeline list must never merge as "all checks passed".
            assert _gitlab_query().required_checks_status() == "pending"

    def test_only_an_older_commits_pipeline_leaves_head_ci_unknown(self) -> None:
        older_commit = {"id": 7, "status": "success", "sha": "b" * 40, "source": "push"}
        with patch_gitlab(PipelinesGitLabClient([older_commit])):
            assert _gitlab_query().required_checks_status() == "unreadable"

    def test_pipeline_query_failure_returns_unreadable(self) -> None:
        # A pipeline query that could not be made observed no red — it observed
        # nothing. Still refused (``REFUSING_CHECK_VERDICTS``), now under its own word.
        with patch_gitlab(FailingGitLabClient()):
            verdict = _gitlab_query().required_checks_status()
        assert verdict == "unreadable"
        assert verdict in REFUSING_CHECK_VERDICTS

    def test_selects_head_sha_pipeline_ignoring_canceled_merge_train(self) -> None:
        # The pipelines endpoint interleaves a canceled merge-train pipeline
        # ahead of the real head-branch pipeline; selecting pipelines[0] would
        # misread a green MR as failed and brick the keystone merge gate.
        train_sha = "b" * 40
        pipelines = [
            {
                "id": 999,
                "status": "canceled",
                "sha": train_sha,
                "ref": f"refs/merge-requests/{PR_IID}/train",
                "source": "merge_train",
            },
            {"id": 100, "status": "success", "sha": SHA, "source": "merge_request_event"},
        ]

        with patch_gitlab(PipelinesGitLabClient(pipelines)):
            assert _gitlab_query().required_checks_status() == "green"


_PROJECT_PATH = "projects/acme%2Fwidget"
_MR_PATH = f"{_PROJECT_PATH}/merge_requests/{PR_IID}"


def _skipped_head(*, project: dict[str, object] | None = None, project_status: int = 0) -> GitLabWire:
    """A head pipeline whose every job ``rules:`` skipped, on a project whose skipped-pipeline policy is *project*."""
    return GitLabWire(
        {
            _MR_PATH: {"iid": PR_IID, "sha": SHA},
            f"{_MR_PATH}/pipelines": [{"id": 1, "status": "skipped", "sha": SHA, "source": "merge_request_event"}],
            _PROJECT_PATH: {
                "id": PROJECT_ID,
                "path_with_namespace": GITLAB_SLUG,
                "path": "widget",
                **(project or {}),
            },
        },
        failures={_PROJECT_PATH: project_status} if project_status else None,
    )


class TestSkippedHeadPipelineFollowsTheProjectSetting(TestCase):
    """Skipped is settled, but merges only where GitLab's "skipped pipelines are considered successful" is on."""

    def test_a_project_that_counts_skipped_as_successful_merges_it_as_green(self) -> None:
        with patch_gitlab(_skipped_head(project={"allow_merge_on_skipped_pipeline": True})):
            assert _gitlab_query().required_checks_status() == "green"

    def test_a_project_that_requires_a_succeeding_pipeline_blocks_it(self) -> None:
        with patch_gitlab(_skipped_head(project={"allow_merge_on_skipped_pipeline": False})):
            assert _gitlab_query().required_checks_status() == "failed"

    def test_a_project_payload_without_the_setting_fails_closed(self) -> None:
        with patch_gitlab(_skipped_head()):
            verdict = _gitlab_query().required_checks_status()
        assert verdict == "unreadable"
        assert verdict in REFUSING_CHECK_VERDICTS

    def test_an_unreadable_project_fails_closed(self) -> None:
        with patch_gitlab(_skipped_head(project_status=500)):
            assert _gitlab_query().required_checks_status() == "unreadable"

    def test_the_merge_chokepoint_refuses_a_skipped_head_the_project_does_not_count_as_success(self) -> None:
        with (
            patch_gitlab(_skipped_head(project={"allow_merge_on_skipped_pipeline": False})),
            pytest.raises(MergePreconditionError, match="refusing bound merge"),
        ):
            assert_ci_not_failed(_gitlab_query())

    def test_control_the_merge_chokepoint_passes_a_skipped_head_the_project_counts_as_success(self) -> None:
        with patch_gitlab(_skipped_head(project={"allow_merge_on_skipped_pipeline": True})):
            assert_ci_not_failed(_gitlab_query())

    def test_a_head_that_was_not_skipped_never_reads_the_project(self) -> None:
        wire = GitLabWire(
            {
                _MR_PATH: {"iid": PR_IID, "sha": SHA},
                f"{_MR_PATH}/pipelines": [{"id": 1, "status": "success", "sha": SHA, "source": "merge_request_event"}],
            }
        )
        with patch_gitlab(wire):
            assert _gitlab_query().required_checks_status() == "green"
        assert _PROJECT_PATH not in wire.paths


class TestExecuteBoundMergeGitLab(TestCase):
    def setUp(self) -> None:
        # The merge-verdict gate at the top of execute_bound_merge needs a
        # non-stale, independent merge_safe verdict at the bound head.
        record_owned_pr_for_test(slug=GITLAB_SLUG, pr_id=PR_IID, head_sha=SHA)
        seed_merge_safe_verdict(slug=GITLAB_SLUG, pr_id=PR_IID, sha=SHA)

    def test_uses_the_put_merge_endpoint_bound_to_the_sha(self) -> None:
        stub = GitLabApiStub(merge_sha="commit-sha-12345")
        with patch_gitlab(stub):
            result = _merge_at(SHA)
        assert result == "commit-sha-12345"
        assert f"projects/acme%2Fwidget/merge_requests/{PR_IID}/merge" in stub.calls
        assert stub.merge_payloads == [
            {
                "sha": SHA,
                "squash": True,
                "squash_commit_message": MR_TITLE,
                "merge_commit_message": f"{MR_TITLE}\n\nTidies the widget.",
            }
        ]

    def test_a_footer_in_the_description_is_refused_before_the_merge_request(self) -> None:
        footer = "\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)"
        stub = GitLabApiStub(description=f"Tidies the widget.\n\n{footer}")
        with patch_gitlab(stub), pytest.raises(MergePreconditionError, match="AI-signature"):
            _merge_at(SHA)
        assert stub.merge_payloads == []

    def test_merge_failure_raises_precondition_error(self) -> None:
        # HTTP 422 is a policy refusal — a verdict on the merge, never retried.
        refused = GitLabApiStub(
            merge_status=httpx.codes.UNPROCESSABLE_ENTITY,
            merge_body=json.dumps({"message": "Branch cannot be merged"}),
        )
        with patch_gitlab(refused), pytest.raises(MergePreconditionError):
            _merge_at(SHA)

    def test_head_moved_raises_head_moved_error(self) -> None:
        moved = GitLabApiStub(
            merge_status=httpx.codes.CONFLICT,
            merge_body=json.dumps({"message": "SHA does not match HEAD of source branch"}),
        )
        with patch_gitlab(moved), pytest.raises(MergeHeadMovedError):
            _merge_at(SHA)

    def test_transient_response_is_retried_then_succeeds(self) -> None:
        transient_then_ok = ScriptedMergeGitLabClient(
            [
                gitlab_response(httpx.codes.BAD_GATEWAY, ""),
                gitlab_response(httpx.codes.OK, json.dumps({"merge_commit_sha": "gitlab-merged-0"})),
            ],
        )
        with sleep_recorded(), patch_gitlab(transient_then_ok):
            result = _merge_at(SHA)
        assert result == "gitlab-merged-0"
        assert len(transient_then_ok.merge_payloads) == 2, "the GitLab transient response was not retried to success"

    def test_non_dict_merge_response_falls_back_to_expected_head(self) -> None:
        with patch_gitlab(GitLabApiStub(merge_body="[1, 2, 3]")):
            assert _merge_at(SHA) == SHA

    def test_unparseable_merge_response_falls_back_to_expected_head(self) -> None:
        # 2xx but a non-JSON body (success, garbled payload): fall back to
        # the bound expected_head_oid rather than crashing.
        with patch_gitlab(GitLabApiStub(merge_body="not-json-at-all")):
            assert _merge_at(SHA) == SHA


class TestGitLabEndToEndMerge(TestCase):
    """One integration test: full ``merge_ticket_pr`` over a GitLab MR.

    Stubs the GitLab HTTP client only. Walks the entire §17.4.3 chain:
    CodeHostQuery.live_head_sha → pr_is_draft → required_checks_status
    → execute_bound_merge → record_merge_and_advance.
    """

    def test_full_keystone_drives_gitlab_mr_over_http(self) -> None:
        self.enterContext(merging_without_e2e())
        ticket = _make_ticket(gitlab=True)
        clear = _clear(ticket)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        issue_iid = int(GITLAB_ISSUE_URL.rsplit("/", 1)[1])
        stub = GitLabApiStub(
            sha=SHA,
            draft=False,
            pipeline_status="success",
            web_url=f"https://gitlab.com/{GITLAB_SLUG}/-/merge_requests/{PR_IID}",
            closed_by={issue_iid: PR_IID},
        )

        with patch_gitlab(stub):
            outcome: MergeOutcome = merge_ticket_pr(
                clear=clear,
                executing_loop_identity="merge-loop",
            )

        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert outcome.merged_sha == stub.merge_sha
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).exists()
        # The GitLab API path must have been reached; the ``gh`` runner was never
        # patched, so a GitHub-branch regression would fail loudly rather than pass.
        assert any("merge_requests" in call for call in stub.calls)


_DRAFT_PROBE = "teatree.backends.gitlab.client.GitLabCodeHost.fetch_pr_draft_state"


class TestAMergeRequestOnAPrivateRepositoryMergesThroughTheRealProvenanceGate:
    """With no recorded row the forge names the merge request's address, so the private repository is found."""

    @pytest.fixture(autouse=True)
    def _merging_without_e2e(self) -> Iterator[None]:
        with merging_without_e2e():
            yield

    @pytest.fixture(autouse=True)
    def _real_provenance_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", real_provenance_gate)

    def test_a_same_project_author_who_is_no_registered_person_merges(self) -> None:
        ticket = _make_ticket(gitlab=True)
        clear = _clear(ticket)
        seed_merge_safe_verdict(slug=clear.slug, pr_id=clear.pr_id, sha=clear.reviewed_sha)
        stub = GitLabApiStub(
            sha=SHA,
            author="a-colleague",
            same_repo=True,
            web_url=f"https://gitlab.com/{GITLAB_SLUG}/-/merge_requests/{PR_IID}",
        )

        private = {f"gitlab.com/{GITLAB_SLUG}": "PRIVATE"}
        with patch_gitlab(stub), patch("teatree.hooks._repo_visibility.slug_visibility", side_effect=private.get):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        assert outcome.merged_sha == stub.merge_sha
        assert OperatorIdentity.objects.count() == 0


class TestHostKindDetection(TestCase):
    """The CLEAR's ticket ``issue_url`` selects the transport."""

    def test_gitlab_com_issue_url_resolves_to_gitlab(self) -> None:
        ticket = _make_ticket(gitlab=True)
        clear = _clear(ticket)
        assert resolve_host_kind(clear, repo_slug=GITLAB_SLUG) == "gitlab"

    def test_self_hosted_gitlab_issue_url_resolves_to_gitlab(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url=_GITLAB_SELF_HOSTED_URL,
        )
        clear = _clear(ticket)
        assert resolve_host_kind(clear, repo_slug=GITLAB_SLUG) == "gitlab"

    def test_github_issue_url_resolves_to_github(self) -> None:
        ticket = _make_ticket(gitlab=False)
        clear = _clear(ticket, slug="souliane/teatree", pr_id=1)
        assert resolve_host_kind(clear, repo_slug="souliane/teatree") == "github"

    def test_missing_issue_url_no_longer_defaults_to_github(self) -> None:
        # The legacy ``or "github"`` default bound the GitHub transport against
        # a GitLab MR for every ticketless CLEAR. An unresolvable forge now
        # fails loud; the sanctioned escape is the recorded ``host_kind``.
        clear = MergeClear.objects.create(
            ticket=None,
            pr_id=1,
            slug=GITLAB_SLUG,
            reviewed_sha=SHA,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            pytest.raises(MergePreconditionError, match="could not resolve the forge"),
        ):
            resolve_host_kind(clear, repo_slug=GITLAB_SLUG)


class TestFetchPrDraftStateGitLab(TestCase):
    """The draft read is the one GitLab keystone probe on the HTTP transport.

    It also gates the review-request broadcast, which runs headless where no
    ``glab`` binary exists — see ``backends.gitlab.client.fetch_pr_draft_state``.
    The forge-payload mapping lives in ``test_gitlab_code_host.py``; here we pin
    that the keystone query reaches it and that an UNREADABLE probe holds the
    merge instead of waving it through.
    """

    def test_draft_refuses_at_the_floor(self) -> None:
        with (
            _http_draft_state(DraftState.DRAFT),
            pytest.raises(MergePreconditionError, match="is in draft state"),
        ):
            assert_not_draft(_gitlab_query())

    def test_confirmed_non_draft_clears_the_floor(self) -> None:
        with _http_draft_state(DraftState.NOT_DRAFT):
            assert_not_draft(_gitlab_query())

    def test_unreadable_draft_state_holds_the_merge(self) -> None:
        with (
            _http_draft_state(DraftState.UNKNOWN),
            pytest.raises(MergePreconditionError, match="could not be read from the forge"),
        ):
            assert_not_draft(_gitlab_query())

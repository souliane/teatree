"""The forge-transport resolution a CLEAR's merge binds to (``core.merge.host_kind``).

A bare ``owner/repo`` slug carries no host, so the forge has to come from the
CLEAR's own recorded target or from host-bearing evidence. The rule these tests
pin is that there is NO default: the old ``forge_from_remote(issue_url) or
"github"`` bound the GitHub transport against a GitLab MR whenever the CLEAR had
no ticket, which made a managed-repo MR with no teatree Ticket unmergeable
through the sanctioned path while still leaving an unconsumed ``MergeClear``
orphan behind.

Only the unstoppable externals — the forge HTTP/subprocess transport and the
local clone's git remote — are stubbed; every teatree model / FSM / DB write is
real.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.core.backend_protocols import DraftState
from teatree.core.merge import merge_ticket_pr
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.host_kind import declared_scope_forge, pr_web_url_for_repo_slug, resolve_host_kind
from teatree.core.models import ClearIssuanceError, ClearRequest, MergeAudit, MergeClear, Ticket
from teatree.core.review.self_review_note import MARKER_PREFIX
from tests._declared_repos import declaring, entry
from tests.teatree_core.conftest import record_owned_pr_for_test, seed_merge_safe_verdict

pytestmark = pytest.mark.django_db  # ast-grep-ignore: ac-django-no-pytest-django-db

_SHA = "d" * 40
_GITLAB_SLUG = "acme-eng/widget-api"
_MR_IID = 120
_DRAFT_PROBE = "teatree.core.merge.ci_rollup.CodeHostQuery.pr_draft_state"


@pytest.fixture(autouse=True)
def _skip_author_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    # The provenance gate is exercised by its own suites; these
    # tests target the transport resolution that runs before it.
    monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)


def _overlay_owning(owned_repos: dict[str, list[str]]) -> SimpleNamespace:
    return SimpleNamespace(config=SimpleNamespace(owned_repos=owned_repos))


def _ticketless_clear(**overrides: object) -> MergeClear:
    defaults: dict[str, object] = {
        "ticket": None,
        "pr_id": _MR_IID,
        "slug": _GITLAB_SLUG,
        "reviewed_sha": _SHA,
        "reviewer_identity": "cold-reviewer",
        "gh_verify_result": MergeClear.VerifyResult.GREEN,
        "blast_class": MergeClear.BlastClass.LOGIC,
    }
    defaults.update(overrides)
    return MergeClear.objects.create(**defaults)


class _GitLabApiStub:
    """A ``GitLabAPI`` stand-in: scripted REST payloads, records the endpoint per call.

    The GitLab merge surface speaks httpx, not the ``glab`` binary, so the
    stub sits under :class:`GitLabApiMergeRpc` — the transport this test asserts is
    reached stays real.
    """

    def __init__(self, *, merge_sha: str = "gitlab-merged-sha") -> None:
        self.merge_sha = merge_sha
        self.calls: list[str] = []

    def resolve_project(self, repo: str) -> object:
        self.calls.append(f"resolve_project:{repo}")
        return SimpleNamespace(project_id=1, full_path=repo)

    def get_json(self, endpoint: str) -> object:
        self.calls.append(endpoint)
        if "/pipelines" in endpoint:
            return [{"id": 1, "status": "success", "sha": _SHA}]
        return {
            "iid": _MR_IID,
            "sha": _SHA,
            "draft": False,
            "state": "opened",
            "title": "Tidy the widget",
            "author": {"username": "merge-bot"},
        }

    def current_username(self) -> str:
        return "merge-bot"

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        del require_list
        self.calls.append(endpoint)
        if "/notes" in endpoint:
            body = f"{MARKER_PREFIX} sha={_SHA} verdict=merge_safe -->"
            return [{"id": 901, "author": {"username": "merge-bot"}, "body": body}]
        # A real open MR always carries at least one diff, so an empty list is a failed
        # read the substrate gate holds on — scripted here rather than left blank.
        return [{"new_path": "README.md"}] if "/diffs" in endpoint else []

    def put_response(
        self,
        endpoint: str,
        payload: dict[str, object] | None = None,
        *,
        idempotent: bool = True,
    ) -> httpx.Response:
        del payload, idempotent
        self.calls.append(endpoint)
        return httpx.Response(
            200,
            text=json.dumps({"state": "merged", "merge_commit_sha": self.merge_sha}),
            request=httpx.Request("PUT", f"https://gitlab.example/api/v4/{endpoint}"),
        )


class TestResolveHostKind(TestCase):
    def test_recorded_forge_resolves_a_ticketless_clear(self) -> None:
        clear = _ticketless_clear(host_kind="gitlab")
        assert resolve_host_kind(clear, repo_slug=_GITLAB_SLUG) == "gitlab"

    def test_recorded_forge_outranks_the_ticket_issue_url(self) -> None:
        # An explicit target is the operator's statement about WHERE the MR
        # lives; a ticket filed on another forge must not override it.
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://github.com/souliane/teatree/issues/1")
        clear = _ticketless_clear(ticket=ticket, host_kind="gitlab")
        assert resolve_host_kind(clear, repo_slug=_GITLAB_SLUG) == "gitlab"

    def test_an_unknown_recorded_forge_raises_rather_than_deriving_around_it(self) -> None:
        # Deriving past a typo would bind a forge the caller never named — the
        # instruction must fail loud, not be silently discarded.
        ticket = Ticket.objects.create(overlay="acme", issue_url="https://github.com/souliane/teatree/issues/1")
        clear = _ticketless_clear(ticket=ticket, host_kind="bitbucket")
        with pytest.raises(MergePreconditionError, match="unknown forge 'bitbucket'"):
            resolve_host_kind(clear, repo_slug=_GITLAB_SLUG)

    def test_ticket_issue_url_resolves_when_no_forge_recorded(self) -> None:
        ticket = Ticket.objects.create(
            overlay="acme",
            issue_url="https://gitlab.example.com/acme-eng/widget-api/-/issues/9",
        )
        assert resolve_host_kind(_ticketless_clear(ticket=ticket), repo_slug=_GITLAB_SLUG) == "gitlab"

    def test_running_clone_origin_resolves_its_own_repo(self) -> None:
        clear = _ticketless_clear(slug="souliane/teatree")
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=Path("/tmp/clone")),
            patch(
                "teatree.core.merge.host_kind.remote_url",
                return_value="git@github.com:souliane/teatree.git",
            ),
        ):
            assert resolve_host_kind(clear, repo_slug="souliane/teatree") == "github"

    def test_running_clone_origin_naming_another_repo_yields_nothing(self) -> None:
        # The clone's host says nothing about where a DIFFERENT repo lives.
        clear = _ticketless_clear()
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=Path("/tmp/clone")),
            patch(
                "teatree.core.merge.host_kind.remote_url",
                return_value="git@github.com:souliane/teatree.git",
            ),
            pytest.raises(MergePreconditionError, match="could not resolve the forge"),
        ):
            resolve_host_kind(clear, repo_slug=_GITLAB_SLUG)

    def test_unresolvable_forge_fails_loud_instead_of_defaulting(self) -> None:
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            pytest.raises(MergePreconditionError, match="--forge gitlab"),
        ):
            resolve_host_kind(_ticketless_clear(), repo_slug=_GITLAB_SLUG)


class TestDeclaredScopeForge(TestCase):
    """``owned_repos`` is forge-host-keyed, so it names where a namespace is hosted."""

    def test_declared_host_resolves_the_namespaces_forge(self) -> None:
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch(
                "teatree.core.merge.host_kind.get_all_overlays",
                return_value={"acme": _overlay_owning({"gitlab.com": ["acme-eng"]})},
            ),
        ):
            assert resolve_host_kind(_ticketless_clear(), repo_slug=_GITLAB_SLUG) == "gitlab"

    def test_a_namespace_no_overlay_declares_stays_unresolved(self) -> None:
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch(
                "teatree.core.merge.host_kind.get_all_overlays",
                return_value={"acme": _overlay_owning({"github.com": ["souliane"]})},
            ),
            pytest.raises(MergePreconditionError, match="could not resolve the forge"),
        ):
            resolve_host_kind(_ticketless_clear(), repo_slug=_GITLAB_SLUG)

    def test_two_forges_claiming_one_namespace_refuse_rather_than_pick(self) -> None:
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch(
                "teatree.core.merge.host_kind.get_all_overlays",
                return_value={
                    "acme": _overlay_owning({"gitlab.com": ["acme-eng"]}),
                    "mirror": _overlay_owning({"github.com": ["acme-eng"]}),
                },
            ),
            pytest.raises(MergePreconditionError, match="ambiguous forge"),
        ):
            resolve_host_kind(_ticketless_clear(), repo_slug=_GITLAB_SLUG)

    def test_a_broken_overlay_registry_degrades_to_the_actionable_refusal(self) -> None:
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            patch("teatree.core.merge.host_kind.get_all_overlays", side_effect=RuntimeError("registry down")),
            pytest.raises(MergePreconditionError, match="could not resolve the forge"),
        ):
            resolve_host_kind(_ticketless_clear(), repo_slug=_GITLAB_SLUG)


class TestTheReposRowStatesTheForge:
    """A repository the instance declares needs no second declaration of the forge that serves it."""

    def test_a_declared_repository_is_on_its_stated_forge(self) -> None:
        with (
            declaring([entry("shop", "acme/shop", forge="github")]),
            patch("teatree.core.merge.host_kind.get_all_overlays", return_value={}),
        ):
            assert declared_scope_forge("Acme/Shop") == "github"
            assert pr_web_url_for_repo_slug("acme/shop", 8) == "https://github.com/acme/shop/pull/8"
            assert declared_scope_forge("acme/other") == ""


class TestPrWebUrlForRepoSlug(TestCase):
    """The PR URL is built on the host the repo lives on, never a guessed public forge."""

    def test_the_url_names_the_host_that_serves_the_repo(self) -> None:
        cases = [
            (
                "git@gitlab.selfhost.example:acme-eng/widget-api.git",
                {"github.com": ["acme-eng"]},
                f"https://gitlab.selfhost.example/{_GITLAB_SLUG}/-/merge_requests/{_MR_IID}",
            ),
            ("", {"github.com": ["acme-eng"]}, f"https://github.com/{_GITLAB_SLUG}/pull/{_MR_IID}"),
            ("", {"gitlab.selfhost.example": ["acme-eng"], "gitlab.com": ["acme-eng"]}, ""),
            ("", {"github.com": ["souliane"]}, ""),
        ]
        for origin, owned, expected in cases:
            with (
                self.subTest(origin=origin, owned=owned),
                patch("teatree.core.merge.host_kind.find_project_root", return_value=Path("/tmp/clone")),
                patch("teatree.core.merge.host_kind.remote_url", return_value=origin),
                patch("teatree.core.merge.host_kind.get_all_overlays", return_value={"acme": _overlay_owning(owned)}),
            ):
                assert pr_web_url_for_repo_slug(_GITLAB_SLUG, _MR_IID) == expected


class TestTicketlessGitLabKeystone(TestCase):
    """A ticketless CLEAR finds its MR owner and uses the GitLab transport."""

    def test_ticketless_gitlab_clear_drives_the_gitlab_transport(self) -> None:
        owner = record_owned_pr_for_test(slug=_GITLAB_SLUG, pr_id=_MR_IID, head_sha=_SHA)
        clear = _ticketless_clear(host_kind="gitlab")
        seed_merge_safe_verdict(slug=_GITLAB_SLUG, pr_id=_MR_IID, sha=_SHA)
        stub = _GitLabApiStub()

        with (
            # The §17.4.3 draft floor probes the live forge, which has no credential
            # here and refuses on UNKNOWN. That floor is pinned in
            # test_authorization_gates.py; this case is about the TRANSPORT.
            patch(_DRAFT_PROBE, return_value=DraftState.NOT_DRAFT),
            patch("teatree.backends.gitlab.client.get_client", return_value=stub),
        ):
            outcome = merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

        clear.refresh_from_db()
        owner.refresh_from_db()
        assert outcome.merged_sha == stub.merge_sha
        assert outcome.ticket_state == Ticket.State.MERGED
        assert owner.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert MergeAudit.objects.filter(clear=clear).exists()
        assert any("merge_requests" in call for call in stub.calls), (
            f"the GitLab transport was never reached: {stub.calls}"
        )

    def test_ticketless_clear_without_a_forge_refuses_before_touching_a_forge(self) -> None:
        clear = _ticketless_clear()
        with (
            patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
            pytest.raises(MergePreconditionError, match="could not resolve the forge"),
        ):
            merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")


class TestClearRequestCarriesTheForge(TestCase):
    def test_issue_persists_the_requested_forge(self) -> None:
        clear = MergeClear.issue(
            ClearRequest(
                pr_id=_MR_IID,
                slug=_GITLAB_SLUG,
                reviewed_sha=_SHA,
                reviewer_identity="cold-reviewer",
                host_kind="GitLab",
            )
        )
        assert clear.host_kind == "gitlab"

    def test_issue_refuses_an_unknown_forge(self) -> None:
        with pytest.raises(ClearIssuanceError, match="host_kind"):
            MergeClear.issue(
                ClearRequest(
                    pr_id=_MR_IID,
                    slug=_GITLAB_SLUG,
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    host_kind="bitbucket",
                )
            )

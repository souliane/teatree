import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from click.testing import Result
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli import app
from teatree.cli.review.operator_action import run_operator_action
from teatree.cli.review.operator_target import resolve_operator
from teatree.core.modelkit import gate_registry
from teatree.core.models import OnBehalfApproval, OperatorGrant, OperatorIdentity
from teatree.core.models.operator_grant import OperatorGrantTokens
from tests._consented_approve import consented_approve_through, no_consented_approve
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture

_PR = "org/repo!7"


@contextmanager
def _declared_hosts(owned: dict[str, list[str]]) -> Generator[None]:
    overlays = {"acme": SimpleNamespace(config=SimpleNamespace(owned_repos=owned))}
    with (
        patch("teatree.core.merge.host_kind.find_project_root", return_value=None),
        patch("teatree.core.merge.host_kind.get_all_overlays", return_value=overlays),
    ):
        yield


class TestDefaultForge(TestCase):
    def setUp(self) -> None:
        self.enterContext(no_consented_approve())
        seed_permitting_posture()
        alice = get_user_model().objects.create_superuser(username="alice", email="", password=None)
        OperatorIdentity.objects.create(user=alice, platform="github", handle="alice", external_id="1")
        OperatorGrant.objects.store(
            user=alice,
            forge="github",
            tokens=OperatorGrantTokens(
                access_token="alice-access",
                refresh_token="alice-refresh",
                expires_at=timezone.now() + timedelta(hours=8),
                refresh_expires_at=timezone.now() + timedelta(days=180),
            ),
        )
        self.approval = OnBehalfApproval.record(_PR, "approve", "github:alice")

    def _approve(self, *flags: str) -> Result:
        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "owner-gitlab-token"}),
            patch("teatree.cli.review.operator_action.resolve_operator", wraps=resolve_operator) as resolver,
        ):
            result = CliRunner().invoke(app, ["review", "approve", "org/repo", "7", *flags])
        self.resolved_operators = resolver.call_count
        return result

    def _assert_refused_untouched(self, result: Result, message: str) -> None:
        assert result.exit_code == 1, result.output
        assert message in result.output
        self.approval.refresh_from_db()
        assert self.approval.consumed_at is None

    def test_a_github_namespace_takes_the_writer_s_route_which_needs_the_person_s_gitlab_login(self) -> None:
        with _declared_hosts({"github.com": ["org"]}):
            result = self._approve()

        self._assert_refused_untouched(result, "was given for the GitLab merge request, not this GitHub pull request")
        assert self.resolved_operators == 0

    def test_an_explicit_github_forge_flag_takes_the_github_route_even_on_a_gitlab_namespace(self) -> None:
        with _declared_hosts({"gitlab.com": ["org"]}):
            result = self._approve("--forge", "github")

        self._assert_refused_untouched(result, "was given for the GitLab merge request, not this GitHub pull request")
        assert self.resolved_operators == 0

    def test_an_instance_without_the_github_route_refuses_and_writes_nothing(self) -> None:
        with patch.dict(gate_registry._REGISTRY), _declared_hosts({"github.com": ["org"]}):
            gate_registry.unregister(gate_registry.RESOLVER, gate_registry.GITHUB_OPERATOR_APPROVE)
            result = self._approve()

        self._assert_refused_untouched(result, "no GitHub approval route is installed on this instance")
        assert self.resolved_operators == 0

    def test_undeclared_namespace_defaults_to_gitlab(self) -> None:
        with _declared_hosts({}):
            result = self._approve()

        self._assert_refused_untouched(result, "github:alice has no GitLab operator login")
        assert self.resolved_operators == 1

    def test_declared_gitlab_namespace_resolves_the_gitlab_operator(self) -> None:
        with _declared_hosts({"gitlab.com": ["org"]}):
            result = self._approve()

        self._assert_refused_untouched(result, "github:alice has no GitLab operator login")

    def test_unknown_forge_flag_is_refused_before_any_lookup(self) -> None:
        result = self._approve("--forge", "bitbucket")

        self._assert_refused_untouched(result, "unknown forge 'bitbucket'; valid: github, gitlab")
        assert self.resolved_operators == 0


class TestAnAdminsOrderTakesTheOverlaysRoute(TestCase):
    def setUp(self) -> None:
        self.asked: list[tuple[str, int]] = []

        def consented(repo: str, iid: int) -> tuple[str, int]:
            self.asked.append((repo, iid))
            return "OK approved", 0

        self.enterContext(consented_approve_through(consented))
        self.enterContext(
            patch("teatree.cli.review.operator_action.resolve_operator", side_effect=PermissionError("no grant"))
        )

    def test_an_order_from_slack_approves_through_the_overlays_route(self) -> None:
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:the.admin", source="slack:D1:1.000001")

        assert run_operator_action("org/repo", 7, "approve", "") == ("OK approved", 0)
        assert self.asked == [("org/repo", 7)]

    def test_a_typed_consent_takes_the_same_route(self) -> None:
        OnBehalfApproval.record("org/repo!7", "approve", "gitlab:the.admin")

        assert run_operator_action("org/repo", 7, "approve", "gitlab") == ("OK approved", 0)

    def test_no_consent_and_an_unapproval_keep_the_operators_own_grant(self) -> None:
        assert run_operator_action("org/repo", 7, "approve", "gitlab") == ("no grant", 1)
        assert run_operator_action("org/repo", 7, "unapprove", "gitlab") == ("no grant", 1)
        assert self.asked == []

import pytest
from django.test import TestCase

from teatree.cli.agent import _configured_cli_runtime
from teatree.seam_default import overlay_settings, repos
from teatree.seam_default.overlay import DefaultOverlay
from teatree.secret_store.pass_store import pass_or_default


class TestOverlayRepoSpecsCoverage:
    """The per-repo default-branch map covers every repo the overlay owns.

    ``declared_repos().default_branches`` is consulted by the auto-merge guardrail
    (the ``target_is_default_branch`` merge rule) to resolve an MR's expected
    default branch — a missing entry there silently falls back to ``main`` and
    would block a legitimate merge, so the coverage invariant is load-bearing.
    """

    def test_every_repo_in_get_repos_has_a_default_branch(self) -> None:
        missing = [r for r in DefaultOverlay().get_repos() if r not in repos.declared_repos().default_branches]
        assert missing == [], f"the declared default branches are missing entries for {missing}"


def test_agent_cli_resolves_factory_runtime_by_attendance() -> None:
    assert _configured_cli_runtime(task="") == "claude-code"
    assert _configured_cli_runtime(task="run unattended") == "claude-code"


def test_pass_or_default_returns_first_line_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.secret_store.pass_store.read_pass", lambda _entry: "my-secret")

    assert pass_or_default("any/entry") == "my-secret"


class TestReadsThatTouchTheStore(TestCase):
    def test_pass_or_default_returns_empty_on_failure(self) -> None:
        assert pass_or_default("definitely/nonexistent/pass/entry/xyzzy") == ""

    def test_overlay_config_methods_return_expected_types(self) -> None:
        overlay = DefaultOverlay()
        assert isinstance(overlay.config.get_gitlab_token(), str)
        assert isinstance(overlay.config.get_slack_token(), str)
        assert overlay.config.get_review_broadcast_channels() == []
        assert overlay.config.pr_auto_reviewers == []
        assert overlay.django_app is None


def test_default_merge_branch_constant_is_removed() -> None:
    """Dead constant DEFAULT_MERGE_BRANCH must not exist in overlay_settings.

    The real default branch is resolved at runtime via
    ``declared_repos().default_branches.get(ctx.repo_name, "main")``.
    The constant ``DEFAULT_MERGE_BRANCH = "develop"`` was never consumed and
    would mislead anyone reading the settings module into thinking "develop"
    is the default.
    """
    assert not hasattr(overlay_settings, "DEFAULT_MERGE_BRANCH")

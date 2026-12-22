"""Tests for the DefaultOverlay ``config`` seam (``teatree.seam_default.config``)."""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.apps import apps
from django.test import TestCase as DjangoTestCase

from teatree.core.authoring_credential import authoring_identity_for_remote
from teatree.core.identity_wiring import AuthoringIdentity
from teatree.core.intake.factory_admission import IntakeLabelPolicy, IntakeVerdict, SuppliedFacts, decide_issue_intake
from teatree.core.merge.pr_assignee import pr_reviewers_for_remote
from teatree.core.models import ConfigSetting
from teatree.core.overlay_loader import get_overlay, reset_overlay_cache
from teatree.core.runners.worktree_provision import _append_envrc_lines
from teatree.core.worktree.worktree_env import CACHE_DIRNAME, CACHE_FILENAME
from teatree.eval.discovery import discover_specs
from teatree.eval.loader import load_eval_yaml
from teatree.forge_writer.secret_names import DEFAULT_GITLAB_BOT_NAME
from teatree.google_tokens.broker_client import GITLAB_EVENTS_SOCKET, GitLabEventsTokenSource
from teatree.loops.inbox.loop import MINI_LOOP as INBOX_LOOP
from teatree.ops.apps import OpsAppConfig
from teatree.seam_default import overlay_settings, repos
from teatree.seam_default.config import DefaultOverlayConfig, _default_db_name
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay
from teatree.secret_store.pass_store import pass_or_default
from teatree.skill_support.loading import SkillLoadingPolicy
from tests._declared_repos import declare, entry, pin_row
from tests._github_factory_kit import GITHUB_FACTORY, GITHUB_FACTORY_NAME, declare_github_factory

REPO_ROOT = Path(__file__).resolve().parents[2]
_INSTANCE_COMPANION = "example-instance-playbook"


class TestAppAndConfig:
    def test_app_is_registered(self) -> None:
        assert apps.get_app_config("ops").name == "teatree.ops"
        assert OpsAppConfig.name == "teatree.ops"


class TestRepoCloneUrl:
    """The remote provisioning clones a repo from when the clone root is empty.

    This is what lets the containerized stack — which owns its own workspace
    volume and inherits no operator checkouts — provision at all.
    """

    def test_unknown_repo_declares_no_remote(self) -> None:
        assert DefaultOverlay().repo_clone_url("not-an-factory-repo") == ""

    def test_clone_url_follows_a_self_hosted_api_url(self) -> None:
        assert (
            repos.gitlab_clone_url("https://git.example.com/api/v4", "team/backend")
            == "https://git.example.com/team/backend.git"
        )

    def test_a_repository_declared_on_github_clones_from_github_and_one_on_gitlab_from_the_gitlab(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declare_github_factory(monkeypatch)
        declare(monkeypatch, [entry("backend", "example-group/backend")])
        overlay = DefaultOverlay()

        assert overlay.repo_clone_url(GITHUB_FACTORY_NAME) == f"https://github.com/{GITHUB_FACTORY}.git"
        assert overlay.repo_clone_url("backend") == "https://gitlab.com/example-group/backend.git"


class TestPassOrDefault:
    def test_returns_the_core_secret_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.secret_store.pass_store.read_pass", lambda _entry: "secret")

        assert pass_or_default("dev/psql", "fallback") == "secret"

    def test_uses_fallback_only_when_the_core_reader_reports_absence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.secret_store.pass_store.read_pass", lambda _entry: "")

        assert pass_or_default("dev/psql", "fallback") == "fallback"

    def test_propagates_a_secret_store_read_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreadable(_entry: str) -> str:
            msg = "gpg failed"
            raise RuntimeError(msg)

        monkeypatch.setattr("teatree.secret_store.pass_store.read_pass", unreadable)

        with pytest.raises(RuntimeError, match="gpg failed"):
            pass_or_default("dev/psql", "fallback")

    def test_the_absence_warning_names_no_particular_store(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr("teatree.secret_store.pass_store.read_pass", lambda _entry: "")

        with caplog.at_level(logging.WARNING, logger="teatree.secret_store.pass_store"):
            pass_or_default("dev/psql", "fallback")

        assert "'dev/psql' not found in the secret store" in caplog.text


class TestDefaultDbName:
    def test_without_variant(self) -> None:
        worktree = Path("/tmp/t3-teatree/example-product")
        assert _default_db_name(worktree, "") == "example_product"

    def test_with_variant(self) -> None:
        worktree = Path("/tmp/t3-teatree/example-product")
        assert _default_db_name(worktree, "tenantc") == "example_product_tenantc"


class TestDetectVariant:
    def test_reads_client_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WT_VARIANT", "tenantc")
        assert DefaultOverlay().detect_variant() == "tenantc"

    def test_via_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("WT_VARIANT", "tenantb")
        assert DefaultOverlay().detect_variant() == "tenantb"


class TestOverlayMetadata:
    def test_repos_and_provision_steps_empty_for_nonexistent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None)
        overlay = DefaultOverlay()

        assert overlay.get_repos() == []
        assert (
            overlay.get_provision_steps(
                SimpleNamespace(repo_path="/nonexistent", branch="none", db_name="", extra={}, ticket=None)
            )
            == []
        )

    def test_skill_metadata(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None)
        metadata = DefaultOverlay().get_skill_metadata()

        assert "skill_path" not in metadata
        assert metadata["remote_patterns"] == []

    @pytest.mark.usefixtures("factory_scene")
    @pytest.mark.parametrize(
        "remote_url",
        [
            "git@gitlab.com:example-group/tooling/example-factory.git",
            "https://gitlab.com/example-group/example-product.git",
        ],
    )
    def test_session_start_demands_the_instance_companions_in_a_factory_checkout(
        self, tmp_path: Path, remote_url: str
    ) -> None:
        # The SessionStart suggester resolves the overlay from the cwd's git
        # remote alone — no lifecycle skill, no session-active overlay. A product
        # checkout surfaces the instance's companion skills and no skill of the built-in's own.
        with patch("teatree.skill_support.loading._git_remote_urls", return_value=[remote_url]):
            result = SkillLoadingPolicy().select_for_session_start(
                cwd=tmp_path,
                overlay_skill_metadata=DefaultOverlay().get_skill_metadata(),
                loaded_skills=set(),
                companion_skills=[_INSTANCE_COMPANION],
            )

        assert _INSTANCE_COMPANION in result.skills
        assert not [skill for skill in result.skills if skill.endswith("/SKILL.md")]

    @pytest.mark.usefixtures("factory_scene")
    def test_session_start_withholds_the_instance_companions_outside_a_factory_checkout(self, tmp_path: Path) -> None:
        # ANTI-VACUITY TWIN: the single flipped input is the remote. A non-product
        # checkout demands no instance skill.
        with patch(
            "teatree.skill_support.loading._git_remote_urls",
            return_value=["git@github.com:souliane/teatree.git"],
        ):
            result = SkillLoadingPolicy().select_for_session_start(
                cwd=tmp_path,
                overlay_skill_metadata=DefaultOverlay().get_skill_metadata(),
                loaded_skills=set(),
                companion_skills=[_INSTANCE_COMPANION],
            )

        assert _INSTANCE_COMPANION not in result.skills

    def test_every_dotenv_line_in_the_final_envrc_resolves(self, tmp_path: Path) -> None:
        """One missing ``dotenv`` target makes direnv refuse the whole ``.envrc``.

        Asserting the hook's return in isolation pinned the stale in-worktree
        path instead of catching it; the invariant lives in the composed file.
        """
        wt_path = tmp_path / "8680-story3" / "example-product"
        wt_path.mkdir(parents=True)
        cache = wt_path.parent / CACHE_DIRNAME / "example-product" / CACHE_FILENAME
        cache.parent.mkdir(parents=True)
        cache.write_text("POSTGRES_DB=x\n")

        overlay = DefaultOverlay()
        worktree = SimpleNamespace(repo_path=str(wt_path), branch="", db_name="", extra={}, ticket=None)
        core_lines = [f"dotenv ../{CACHE_DIRNAME}/example-product/{CACHE_FILENAME}"]
        _append_envrc_lines(str(wt_path), core_lines + overlay.envrc_lines(worktree))

        targets = [
            line.split(" ", 1)[1].strip()
            for line in (wt_path / ".envrc").read_text().splitlines()
            if line.startswith("dotenv ")
        ]
        assert targets, "the composed .envrc must load the env cache"
        assert [t for t in targets if not (wt_path / t).is_file()] == []

    def test_get_issue_title_delegates_to_code_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """OverlayBase.get_issue_title delegates to the code-host backend."""
        mock_host = MagicMock()
        mock_host.get_issue.return_value = {"title": "Fix Login Bug"}
        monkeypatch.setattr("teatree.backends.loader.get_code_host", lambda _self: mock_host)

        overlay = DefaultOverlay()
        title = overlay.get_issue_title("https://gitlab.com/example-group/example-product/-/issues/42")
        assert title == "Fix Login Bug"
        mock_host.get_issue.assert_called_once_with("https://gitlab.com/example-group/example-product/-/issues/42")

    def test_get_issue_title_returns_empty_when_no_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns empty string when no code-host backend is configured."""
        monkeypatch.setattr("teatree.backends.loader.get_code_host", lambda _self: None)

        overlay = DefaultOverlay()
        title = overlay.get_issue_title("https://gitlab.com/example-group/example-product/-/issues/999")
        assert title == ""

    def test_get_issue_title_returns_empty_on_backend_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Returns empty string when backend raises."""
        mock_host = MagicMock()
        mock_host.get_issue.side_effect = OSError("timeout")
        monkeypatch.setattr("teatree.backends.loader.get_code_host", lambda _self: mock_host)

        overlay = DefaultOverlay()
        title = overlay.get_issue_title("https://gitlab.com/example-group/example-product/-/issues/999")
        assert title == ""

    def test_workspace_repos(self) -> None:
        assert DefaultOverlay().get_workspace_repos() == list(repos.declared_repos().names)


class TestToolManifestAndRegistryAgree:
    """The CLI builds `t3 teatree tool` from the manifest; `tool run` dispatches from the registry."""


class TestOverlayConfig:
    def test_get_gitlab_url(self) -> None:
        assert DefaultOverlay().config.get_gitlab_url() == "https://gitlab.com/api/v4"

    def test_an_assigned_core_issue_is_admitted(self) -> None:
        config = DefaultOverlayConfig()
        assert "core-frozen" not in config.exclude_labels
        assert (
            decide_issue_intake(
                {"labels": ["core-frozen"]},
                supplied=SuppliedFacts(work_exists=False, assigned_to_factory=True),
                label_policy=IntakeLabelPolicy(exclude=frozenset(config.exclude_labels)),
            )
            == IntakeVerdict.ACT_ASSIGNED
        )


_E2E_ENV_VARS = (
    "BASE_URL",
    "DJANGO_SUPERUSER_PASSWORD",
    "E2E_TARGET",
    "T3_E2E_TARGET",
    "E2E_LOGIN_MODE",
    "T3_E2E_LOGIN_MODE",
    "TENANTB_PORTAL_SSO_PASSWORD",
    "TENANTB_SELFSERVICE_SSO_PASSWORD",
)


@pytest.fixture
def clean_e2e_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _E2E_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


class TestEvalScenarioDiscovery:
    """The overlay's behavioral eval scenarios are discovered through core.

    Core's eval wave walks every overlay's
    ``get_eval_scenarios_dir()`` in ``teatree.eval.discovery.discover_specs``,
    which backs ``t3 eval list`` / ``t3 eval run``.
    Without the override the overlay's scenarios are invisible to all of it.
    """

    def _specs_dir(self) -> Path:
        return Path(__file__).resolve().parents[2] / "evals" / "specs"

    def test_hook_returns_repo_evals_specs_dir(self) -> None:
        result = DefaultOverlay().get_eval_scenarios_dir()
        assert result == self._specs_dir()
        assert result is not None
        assert result.is_dir()

    def test_specs_dir_holds_scenario_yaml(self) -> None:
        yamls = list(self._specs_dir().glob("*.yaml"))
        assert yamls, "no overlay eval scenario YAML found"

    def test_core_discovery_includes_overlay_scenarios(self) -> None:
        discovered = {spec.name for spec in discover_specs()}
        assert "skill_library_fix_asks_no_feature_flag_question" in discovered

    def test_overlay_specs_load_through_core_loader(self) -> None:
        for path in sorted(self._specs_dir().glob("*.yaml")):
            specs = load_eval_yaml(path)
            assert specs, f"core loader returned no specs for {path}"
            for spec in specs:
                assert spec.name
                assert spec.matchers


class TestLifecycleSkillWiring:
    """A phase's skills load by config, not by a human remembering to ask."""

    def test_an_unwired_phase_adds_nothing(self) -> None:
        assert DefaultOverlay().config.get_stage_skills("shipping") == []


class TestReviewSkillDeclaration:
    def test_no_other_review_skill_substitutes_for_it(self) -> None:
        assert DefaultOverlay().config.review_skill_alternates == []


class TestMrAuthorTokenIsScopedToTheFactoryRepos:
    """The bot authors merge requests on the factory's own two repos only.

    An account cannot approve a merge request it authored.
    """

    OWNER = "owner-token"
    BOT = "bot-token"

    @classmethod
    def _tokens(cls) -> dict[str, str]:
        return {
            overlay_settings.GITLAB_TOKEN_PASS_KEY: cls.OWNER,
            overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY: cls.BOT,
        }

    @classmethod
    def _resolve(cls, remote: str) -> str:
        with patch("teatree.utils.secrets.read_pass", side_effect=cls._tokens().__getitem__):
            return DefaultOverlayConfig().get_gitlab_token_for_remote(remote)

    @pytest.mark.parametrize(
        "remote",
        [
            "git@gitlab.com:example-group/tooling/example-factory.git",
            "https://gitlab.com/example-group/tooling/example-factory.git",
            "ssh://git@gitlab.com/example-group/tooling/example-factory",
            "git@gitlab.com:example-group/tooling/billingapi.git",
            "https://gitlab.com/example-group/tooling/billingapi.git",
            "ssh://git@gitlab.com/example-group/tooling/billingapi",
        ],
    )
    def test_the_factory_repos_are_authored_by_the_bot(self, remote: str) -> None:
        assert self._resolve(remote) == self.BOT

    @pytest.mark.parametrize(
        "remote",
        [
            "git@evil.example:example-group/tooling/billingapi.git",
            "https://evil.example/example-group/tooling/billingapi.git",
            "ssh://git@evil.example:2222/example-group/tooling/billingapi.git",
        ],
    )
    def test_a_declared_slug_on_a_foreign_host_keeps_the_ordinary_token(self, remote: str) -> None:
        assert self._resolve(remote) == self.OWNER

    def test_host_matching_is_case_insensitive_and_ignores_transport_ports(self) -> None:
        config = DefaultOverlayConfig()
        config.gitlab_url = "https://GITLAB.COM:8443/api/v4"

        with patch("teatree.utils.secrets.read_pass", side_effect=self._tokens().__getitem__):
            assert (
                config.get_gitlab_token_for_remote("ssh://git@gitlab.com:2222/example-group/tooling/billingapi.git")
                == self.BOT
            )

    def test_an_unknown_slug_on_the_configured_host_keeps_the_ordinary_token(self) -> None:
        remote = "git@gitlab.com:example-group/tooling/unknown.git"
        assert self._resolve(remote) == self.OWNER

    def test_billingapi_mr_assigns_the_owner_as_reviewer(self) -> None:
        remote = "git@gitlab.com:example-group/tooling/billingapi.git"

        with patch("teatree.utils.secrets.read_pass", side_effect=self._tokens().__getitem__):
            assert pr_reviewers_for_remote(DefaultOverlay(), remote) == overlay_settings.PR_AUTO_REVIEWERS

    @pytest.mark.parametrize(
        "remote",
        [
            "git@gitlab.com:example-group/example-product.git",
            "https://gitlab.com/example-group/example-product.git",
            "git@gitlab.com:example-group/example-client.git",
            "https://gitlab.com/example-group/example-client.git",
        ],
    )
    def test_product_repos_keep_the_ordinary_token(self, remote: str) -> None:
        assert self._resolve(remote) == self.OWNER

    @pytest.mark.parametrize(
        "remote",
        [
            "git@gitlab.com:example-group/tooling/example-factory-e2e.git",
            "git@gitlab.com:example-group/tooling/billingapi-e2e.git",
            "git@gitlab.com:someone-else/example-factory.git",
            "git@gitlab.com:someone-else/billingapi.git",
            "git@gitlab.com:example-group/tooling/example-factory/-/issues/32",
            "",
        ],
    )
    def test_a_near_miss_slug_never_reaches_the_bot(self, remote: str) -> None:
        assert self._resolve(remote) == self.OWNER

    def test_the_bot_credential_is_read_from_its_own_pass_entry(self) -> None:
        requested: list[str] = []
        with patch("teatree.utils.secrets.read_pass", side_effect=requested.append):
            DefaultOverlayConfig().get_gitlab_token_for_remote("git@gitlab.com:example-group/tooling/billingapi.git")

        assert requested == ["gitlab/pat-factory-bot"]

    def test_the_review_surface_reads_the_owner_credential_not_the_bots(self) -> None:
        # The approval the agent records must land under the owner's account. The review
        # CLI reads `get_gitlab_token`, so the bot's per-remote credential — the one the
        # forge bars from approving — must never be what answers there.
        with patch("teatree.utils.secrets.read_pass", side_effect=self._tokens().__getitem__):
            assert DefaultOverlayConfig().get_gitlab_token() == self.OWNER


class TestGitLabTokenForRemote:
    """The authoring answer every core caller reads: the bot for the factory repos, the owner for everything else."""

    OWNER = "owner-token"
    BOT = "bot-token"
    WRITE_CANARY = "product-write-token-canary"
    FACTORY_REMOTE = "git@gitlab.com:example-group/tooling/example-factory.git"
    PRODUCT_REMOTE = "git@gitlab.com:example-group/example-product.git"
    OTHER_PRODUCT_REMOTE = "https://gitlab.com/example-group/example-client.git"
    FOREIGN_REMOTE = "git@evil.example:example-group/example-product.git"
    WRITER_SOCKET = "/run/factory-forge-writer/writer.sock"

    @classmethod
    def _entries(cls) -> dict[str, str]:
        return {
            overlay_settings.GITLAB_TOKEN_PASS_KEY: cls.OWNER,
            overlay_settings.GITLAB_FACTORY_BOT_TOKEN_PASS_KEY: cls.BOT,
            DEFAULT_GITLAB_BOT_NAME: cls.WRITE_CANARY,
        }

    def _resolve(self, remote: str, *, on_writer_venue: bool = False) -> str:
        environment = {"FACTORY_FORGE_WRITER_SOCKET": self.WRITER_SOCKET} if on_writer_venue else {}
        canary_for_any_secret = SimpleNamespace(returncode=0, stdout=self._entries()[DEFAULT_GITLAB_BOT_NAME])
        with (
            patch.dict("os.environ", environment),
            patch("teatree.utils.secrets.read_pass", side_effect=self._entries().__getitem__),
            patch("teatree.forge_writer.secret_fetch.run_bounded_group", return_value=canary_for_any_secret),
        ):
            return DefaultOverlayConfig().get_gitlab_token_for_remote(remote)

    @pytest.mark.parametrize("on_writer_venue", [False, True])
    def test_the_factory_repos_are_always_the_bots_whatever_the_venue(self, *, on_writer_venue: bool) -> None:
        assert self._resolve(self.FACTORY_REMOTE, on_writer_venue=on_writer_venue) == self.BOT

    @pytest.mark.parametrize("on_writer_venue", [False, True])
    @pytest.mark.parametrize("remote", [PRODUCT_REMOTE, OTHER_PRODUCT_REMOTE, FOREIGN_REMOTE])
    def test_a_remote_the_bot_does_not_author_gets_the_owner_never_the_writers_token(
        self, remote: str, *, on_writer_venue: bool
    ) -> None:
        assert self._resolve(remote, on_writer_venue=on_writer_venue) == self.OWNER

    @pytest.mark.parametrize("on_writer_venue", [False, True])
    def test_authoring_a_product_remote_is_still_the_owner_identity(self, *, on_writer_venue: bool) -> None:
        with (
            patch.dict("os.environ", {"FACTORY_FORGE_WRITER_SOCKET": self.WRITER_SOCKET} if on_writer_venue else {}),
            patch("teatree.utils.secrets.read_pass", side_effect=self._entries().__getitem__),
        ):
            identity = authoring_identity_for_remote(self.PRODUCT_REMOTE, fallback=DefaultOverlayConfig())

        assert identity is AuthoringIdentity.OWNER


class TestIntakeExclusionsSurviveTheRegistryRow(DjangoTestCase):
    ROW_EXCLUDES = ("wip", "blocked", "on-hold")

    def setUp(self) -> None:
        registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {"exclude_labels": list(self.ROW_EXCLUDES)}}})
        self.enterContext(patch("teatree.config.load_config", return_value=registry))
        reset_overlay_cache()
        self.addCleanup(reset_overlay_cache)

    def test_the_config_combines_registry_and_builtin_exclusions(self) -> None:
        assert set(get_overlay(FACTORY_OVERLAY).config.exclude_labels) == {
            *self.ROW_EXCLUDES,
            "t3-human-only",
        }

    def test_an_issue_assigned_to_the_factory_is_ignored_when_it_is_human_only(self) -> None:
        excluded = frozenset(get_overlay(FACTORY_OVERLAY).config.exclude_labels)

        verdict = decide_issue_intake(
            {"labels": ["t3-human-only"]},
            supplied=SuppliedFacts(work_exists=False, assigned_to_factory=True),
            label_policy=IntakeLabelPolicy(exclude=excluded),
        )

        assert verdict is IntakeVerdict.IGNORE_EXCLUDED_LABEL


class TestGitLabEventsPullToken(DjangoTestCase):
    def test_the_inbox_pull_takes_its_token_from_the_broker_socket(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", "projects/demo/subscriptions/events")

        (job,) = [job for job in INBOX_LOOP.build_jobs() if job.scanner.name == "gitlab_events"]

        assert job.scanner.token_source == GitLabEventsTokenSource(GITLAB_EVENTS_SOCKET)

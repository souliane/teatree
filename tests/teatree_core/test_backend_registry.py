"""The core → backends builder/loader inversion registry."""

import re

import pytest

from teatree.core import backend_registry
from teatree.deployment_mode import MODE_SETTING, SLACK_OWNER_DM_ONLY_SETTING
from teatree.types import SharePointRemoteSpec
from tests.test_deployment_mode import deployed

_SHAREPOINT_SPEC = SharePointRemoteSpec(
    remote="sp:",
    root="r",
    config_path="c",
    password_command="p",
    site_url="s",
    library_path="l",
)


@pytest.mark.parametrize(("value", "expected"), [("", "full"), ("full", "full"), ("dm_only", "dm_only")])
def test_unset_or_known_slack_scope_profile_parses(value: str, expected: str) -> None:
    assert backend_registry.parse_slack_scope_profile(value) == expected


@pytest.mark.parametrize("value", ["dm-only", "DM_ONLY", "bogus"])
def test_unknown_slack_scope_profile_raises(value: str) -> None:
    with pytest.raises(backend_registry.UnknownSlackScopeProfileError, match="slack_scope_profile"):
        backend_registry.parse_slack_scope_profile(value)


@pytest.mark.parametrize("value", [True, False, ["dm_only"], 0, {"profile": "dm_only"}, None])
def test_wrong_type_slack_scope_profile_raises(value: object) -> None:
    with pytest.raises(backend_registry.UnknownSlackScopeProfileError, match=re.escape(repr(value))):
        backend_registry.parse_slack_scope_profile(value)


def test_unknown_slack_scope_profile_error_is_value_error() -> None:
    assert issubclass(backend_registry.UnknownSlackScopeProfileError, ValueError)


PIN, PERSONAL, CONFLICT = SLACK_OWNER_DM_ONLY_SETTING, {MODE_SETTING: "personal"}, "conflict"


def _never_asked() -> object:
    msg = "the stored profile is read only under the pin"
    raise AssertionError(msg)


@pytest.mark.parametrize(
    ("env", "configured", "stored", "owner_dm_only"),
    [
        pytest.param({}, "", None, False, id="company-unset"),
        pytest.param({}, "full", "full", False, id="company-full"),
        pytest.param({}, "dm_only", None, True, id="company-dm-only"),
        pytest.param({PIN: " "}, "full", None, False, id="blank-is-no-pin"),
        pytest.param({PIN: "0"}, "full", None, True, id="zero-pins"),
        pytest.param({PIN: "off"}, "", None, False, id="off-is-no-pin-in-company"),
        pytest.param({PIN: "on"}, "full", "full", CONFLICT, id="pinned-registry-says-full"),
        pytest.param(PERSONAL, "", None, True, id="personal-unset-profile"),
        pytest.param(PERSONAL, "full", None, True, id="personal-dropped-profile-reads-the-default"),
        pytest.param({**PERSONAL, PIN: "off"}, "", None, True, id="nothing-unpins-personal"),
        pytest.param({**PERSONAL, PIN: ""}, "full", "dm_only", True, id="personal-blank"),
        pytest.param(PERSONAL, "", "full", CONFLICT, id="personal-registry-says-full"),
        pytest.param({MODE_SETTING: "personl"}, "full", None, True, id="unreadable-mode-pins"),
    ],
)
def test_the_slack_pin_is_a_floor_that_an_unset_or_dropped_profile_cannot_widen(
    env: dict[str, str], configured: str, stored: object, owner_dm_only: object
) -> None:
    pinned = env.get(PIN, "").strip() not in {"", "off"} or MODE_SETTING in env
    with deployed(env):
        assert backend_registry.slack_owner_dm_only_pinned() is pinned
        if owner_dm_only == CONFLICT:
            with pytest.raises(backend_registry.SlackScopePinConflictError, match=PIN):
                backend_registry.resolve_slack_owner_dm_only(configured, stored=lambda: stored)
        else:
            ask = (lambda: stored) if pinned else _never_asked
            assert backend_registry.resolve_slack_owner_dm_only(configured, stored=ask) is owner_dm_only


@pytest.mark.parametrize("env", [{}, PERSONAL], ids=["company", "personal"])
def test_a_typo_in_the_scope_profile_raises_with_or_without_the_pin(env: dict[str, str]) -> None:
    with deployed(env), pytest.raises(backend_registry.UnknownSlackScopeProfileError):
        backend_registry.resolve_slack_owner_dm_only("dm-only", stored=lambda: None)


class TestBackendProviderRegistry:
    def test_backends_ready_registers_the_real_provider(self) -> None:
        """``BackendsConfig.ready()`` ran at django.setup() — the real provider resolves."""
        from teatree.backends.backend_provider import ConcreteBackendProvider

        assert isinstance(backend_registry.get_backend_provider(), ConcreteBackendProvider)

    def test_unconfigured_provider_builds_nothing(self) -> None:
        """Fail-SAFE: with no provider registered, builds degrade to None/empty (no crash)."""
        original = backend_registry._provider
        backend_registry._provider = None
        try:
            provider = backend_registry.get_backend_provider()
            assert provider.get_code_host(object()) is None
            assert provider.get_code_host_for_repo(object(), "/tmp/repo") is None
            assert provider.get_code_hosts(object()) == []
            assert provider.get_messaging(object()) is None
            assert provider.get_ci_service(gitlab_token="t", gitlab_url="u") is None
            assert provider.build_sync_backends() == []
            assert provider.build_notion_client(token="t") is None
            assert provider.build_sentry_client(token="t", org="o", base_url="u") is None
            assert provider.build_sharepoint_client(_SHAREPOINT_SPEC) is None
            provider.reset_caches()
        finally:
            backend_registry.register_backend_provider(original)

    def test_unconfigured_provider_raises_on_concrete_build(self) -> None:
        """A concrete build with no backends app is a misconfiguration, not a silent no-op."""
        original = backend_registry._provider
        backend_registry._provider = None
        try:
            provider = backend_registry.get_backend_provider()
            with pytest.raises(RuntimeError, match="no backend provider registered"):
                provider.build_gitlab_host(token="t", base_url="https://gitlab.example")
        finally:
            backend_registry.register_backend_provider(original)

    def test_unconfigured_review_read_is_not_ok(self) -> None:
        """Fail-SAFE: an unconfigured review-history read reports not-ok with no matches."""
        original = backend_registry._provider
        backend_registry._provider = None
        try:
            spec = backend_registry.ReviewSearchSpec(
                token="t",
                channel_id="C1",
                channel_name="rev",
                pr_urls=["https://example/1"],
                oldest_ts="0",
                timeout=1.0,
            )
            read = backend_registry.get_backend_provider().read_recent_review_matches(spec)
            assert read.ok is False
            assert read.matches == []
        finally:
            backend_registry.register_backend_provider(original)

    def test_unconfigured_thread_activity_is_not_ok(self) -> None:
        """Fail-SAFE: an unconfigured thread-activity read reports not-ok, thread absent."""
        original = backend_registry._provider
        backend_registry._provider = None
        try:
            spec = backend_registry.ThreadActivitySpec(
                token="t",
                channel_id="C1",
                thread_ts="1700000000.000100",
                timeout=1.0,
            )
            read = backend_registry.get_backend_provider().read_thread_activity(spec)
            assert read.ok is False
            assert read.exists is False
            assert read.parent_ts == ""
            assert read.latest_reply_ts == ""
            assert read.has_reaction is False
        finally:
            backend_registry.register_backend_provider(original)

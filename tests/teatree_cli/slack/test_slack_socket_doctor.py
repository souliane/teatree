"""``t3 doctor`` Socket Mode readiness — validate + auto-fix per Slack overlay.

Overlays are sourced from the DB ``overlays`` registry (read via the Django ORM
by the doctor, which runs after ``ensure_django``), so the classes seed via
:func:`_seed`.
"""

from collections.abc import Callable
from unittest.mock import patch

import httpx
import pytest

from teatree.backends.slack.socket_mode import REQUIRED_SOCKET_EVENTS, AppTokenProbe, ManifestSocketGaps
from teatree.cli.slack.manifest import _CONFIG_TOKEN_REF, SlackManifestError, build_manifest
from teatree.cli.slack.socket_doctor import (
    Level,
    _check_user_token_ref,
    _fixed_message,
    _no_config_token_message,
    check_slack_socket_mode,
)
from teatree.core.models import ConfigSetting

_APP_SLOT = "teatree/t3/slack-app"
_BOT_SLOT = "teatree/t3/slack-bot"
_CURRENT_MANIFEST = build_manifest(overlay_name="t3")

_T3_FULL = {
    "messaging_backend": "slack",
    "slack_token_ref": "teatree/t3/slack",
    "slack_app_id": "A_T3",
    "slack_user_id": "U1",
}


def _seed(overlays: dict[str, dict]) -> None:
    ConfigSetting.objects.set_value("overlays", overlays)


def _seed_t3() -> None:
    _seed({"t3": dict(_T3_FULL)})


def _pass(mapping: dict[str, str]) -> Callable[[str], str]:
    return lambda key: mapping.get(key, "")


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestAppTokenValidation:
    def test_missing_app_token_is_actionable(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        actions = [f for f in outcome.findings if f.level is Level.ACTION]
        assert any("app-level" in f.message and "connections:write" in f.message for f in actions)
        assert any("pass insert" in f.message and _APP_SLOT in f.message for f in actions)
        # An absent xapp token leaves Socket Mode non-functional until the human
        # mints one — an ACTION counts as not-ok, though never a FAIL.
        assert outcome.ok is False
        assert not any(f.level is Level.FAIL for f in outcome.findings)

    def test_malformed_app_token_is_fail(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xoxb-wrong-slot"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.FAIL and "xapp-" in f.message for f in outcome.findings)
        assert outcome.ok is False

    def test_app_token_missing_scope_is_reported(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch(
                "teatree.cli.slack.socket_doctor.probe_app_connections",
                return_value=AppTokenProbe(ok=False, missing_scope=True, error="missing_scope"),
            ),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.FAIL and "connections:write" in f.message for f in outcome.findings)

    def test_valid_app_token_reports_ok(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        assert outcome.ok
        assert any(f.level is Level.OK and "Socket Mode ready" in f.message for f in outcome.findings)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestManifestAutoFix:
    def test_manifest_gap_is_autofixed_via_update(self) -> None:
        _seed_t3()
        stale = build_manifest(overlay_name="t3")
        # Drop reaction_added — the exact gap the auto-fix must close.
        stale["settings"]["event_subscriptions"]["bot_events"] = sorted(REQUIRED_SOCKET_EVENTS - {"reaction_added"})
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", return_value={"permissions_updated": True}) as upd,
        ):
            outcome = check_slack_socket_mode()
        upd.assert_called_once()
        # The manifest was rewritten, but Socket Mode is live only after the
        # operator reinstalls — an ACTION (awaiting reinstall), not OK.
        assert any(f.level is Level.ACTION and "reaction_added" in f.message for f in outcome.findings)
        assert any("Reinstall" in f.message for f in outcome.findings)
        assert outcome.ok is False

    def test_the_autofix_keeps_the_oauth_redirect_urls_the_app_already_has(self) -> None:
        _seed_t3()
        callback = "https://factory.example/dash/me/secrets/connect/slack/callback/"
        stale = build_manifest(overlay_name="t3", redirect_urls=(callback,))
        stale["settings"]["event_subscriptions"]["bot_events"] = sorted(REQUIRED_SOCKET_EVENTS - {"reaction_added"})
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", return_value={"permissions_updated": True}) as upd,
        ):
            check_slack_socket_mode()

        assert upd.call_args.kwargs["manifest"]["oauth_config"]["redirect_urls"] == [callback]

    def test_the_autofix_keeps_the_name_the_app_already_has(self) -> None:
        _seed_t3()
        stale = build_manifest(overlay_name="t3", display_name="a-renamed-app")
        stale["settings"]["event_subscriptions"]["bot_events"] = sorted(REQUIRED_SOCKET_EVENTS - {"reaction_added"})
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", return_value={"permissions_updated": True}) as upd,
        ):
            check_slack_socket_mode()

        assert upd.call_args.kwargs["manifest"]["display_information"]["name"] == "a-renamed-app"

    def test_doctor_turns_interactivity_on_without_a_reinstall(self) -> None:
        _seed_t3()
        stale = build_manifest(overlay_name="t3")
        stale["settings"]["interactivity"] = {"is_enabled": False}
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", return_value={"ok": True}) as upd,
        ):
            outcome = check_slack_socket_mode()
        upd.assert_called_once()
        assert upd.call_args.kwargs["manifest"]["settings"]["interactivity"] == {"is_enabled": True}
        fixed = [f for f in outcome.findings if "turned Interactivity on" in f.message]
        assert [f.level for f in fixed] == [Level.OK]
        assert not any("Reinstall" in f.message for f in outcome.findings)
        assert outcome.ok

    def test_a_scope_gap_beside_interactivity_still_asks_for_the_reinstall(self) -> None:
        _seed_t3()
        stale = build_manifest(overlay_name="t3")
        stale["settings"]["interactivity"] = {"is_enabled": False}
        stale["settings"]["event_subscriptions"]["bot_events"] = sorted(REQUIRED_SOCKET_EVENTS - {"reaction_added"})
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", _BOT_SLOT: "xoxb-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", return_value={"ok": True}),
        ):
            outcome = check_slack_socket_mode()
        [fixed] = [f for f in outcome.findings if "turned Interactivity on" in f.message]
        assert fixed.level is Level.ACTION
        assert "added events reaction_added" in fixed.message
        assert "Reinstall" in fixed.message
        assert outcome.ok is False

    def test_no_config_token_degrades_manifest_to_action(self) -> None:
        """With no config token stored, the actionable line must be what the operator sees.

        The export authenticates with that very token, so it has to be guarded
        BEFORE the call: previously the export ran first, Slack answered
        ``not_authed``, and the operator got a generic API error while this
        message — the one naming the `pass` key to add — was unreachable.
        """
        _seed_t3()
        stale = build_manifest(overlay_name="t3")
        stale["settings"]["socket_mode_enabled"] = False
        mapping = {_APP_SLOT: "xapp-a"}  # no app-config token
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale) as export,
            patch("teatree.cli.slack.socket_doctor.update_manifest") as upd,
        ):
            outcome = check_slack_socket_mode()
        export.assert_not_called()
        upd.assert_not_called()
        assert any(f.level is Level.ACTION and _CONFIG_TOKEN_REF in f.message for f in outcome.findings)

    def test_current_manifest_reports_ok(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
            patch("teatree.cli.slack.socket_doctor.update_manifest") as upd,
        ):
            outcome = check_slack_socket_mode()
        upd.assert_not_called()
        assert any(f.level is Level.OK and "current" in f.message for f in outcome.findings)

    def test_dm_only_manifest_is_not_rewidened(self) -> None:
        # The footgun guard: a dm_only overlay whose live manifest is already the
        # narrow dm_only set must report OK — the doctor must NOT push the full
        # manifest and re-grant the channel scopes the operator dropped.
        _seed({"t3": {**_T3_FULL, "slack_scope_profile": "dm_only"}})
        dm_current = build_manifest(overlay_name="t3", scope_profile="dm_only")
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=dm_current),
            patch("teatree.cli.slack.socket_doctor.update_manifest") as upd,
        ):
            outcome = check_slack_socket_mode()
        upd.assert_not_called()
        assert any(f.level is Level.OK and "current" in f.message for f in outcome.findings)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestOverlaySelection:
    def test_no_slack_overlays_yields_no_findings(self) -> None:
        _seed({"t3": {"path": "/repo"}})
        assert check_slack_socket_mode().findings == ()

    def test_one_overlay_failure_does_not_abort_others(self) -> None:
        _seed(
            {
                "t3": {"messaging_backend": "slack", "slack_token_ref": "teatree/t3/slack", "slack_app_id": "A_T3"},
                "two": {"messaging_backend": "slack", "slack_token_ref": "teatree/two/slack", "slack_app_id": "A_TWO"},
            }
        )
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a", "teatree/two/slack-app": "xapp-b"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch(
                "teatree.cli.slack.socket_doctor._export_with_rotation",
                side_effect=[RuntimeError("boom"), build_manifest(overlay_name="two")],
            ),
        ):
            outcome = check_slack_socket_mode()
        overlays_seen = {f.overlay for f in outcome.findings}
        assert overlays_seen == {"t3", "two"}
        assert any(f.overlay == "t3" and f.level is Level.WARN and "crashed" in f.message for f in outcome.findings)


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestDegradedPaths:
    def _seed_missing_fields(self) -> None:
        _seed({"t3": {"messaging_backend": "slack"}})

    def test_no_token_ref_and_no_app_id_warn(self) -> None:
        self._seed_missing_fields()
        with patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass({})):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.WARN and "slack_token_ref" in f.message for f in outcome.findings)
        assert any(f.level is Level.WARN and "slack_app_id" in f.message for f in outcome.findings)
        assert outcome.ok

    def test_probe_network_error_warns(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", side_effect=httpx.ConnectError("down")),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.WARN and "could not reach Slack" in f.message for f in outcome.findings)

    def test_probe_other_error_warns(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch(
                "teatree.cli.slack.socket_doctor.probe_app_connections",
                return_value=AppTokenProbe(ok=False, missing_scope=False, error="invalid_auth"),
            ),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=_CURRENT_MANIFEST),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.WARN and "invalid_auth" in f.message for f in outcome.findings)

    def test_manifest_export_error_warns(self) -> None:
        _seed_t3()
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch(
                "teatree.cli.slack.socket_doctor._export_with_rotation",
                side_effect=SlackManifestError("invalid_auth"),
            ),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.WARN and "could not export the manifest" in f.message for f in outcome.findings)

    def test_manifest_update_error_warns(self) -> None:
        _seed_t3()
        stale = build_manifest(overlay_name="t3")
        stale["settings"]["event_subscriptions"]["bot_events"] = sorted(REQUIRED_SOCKET_EVENTS - {"reaction_added"})
        mapping = {_CONFIG_TOKEN_REF: "cfg", _APP_SLOT: "xapp-a"}
        with (
            patch("teatree.cli.slack.socket_doctor.read_pass", side_effect=_pass(mapping)),
            patch("teatree.cli.slack.socket_doctor.probe_app_connections", return_value=AppTokenProbe.valid()),
            patch("teatree.cli.slack.socket_doctor._export_with_rotation", return_value=stale),
            patch("teatree.cli.slack.socket_doctor.update_manifest", side_effect=SlackManifestError("boom")),
        ):
            outcome = check_slack_socket_mode()
        assert any(f.level is Level.WARN and "manifest update failed" in f.message for f in outcome.findings)


class TestFindingMessages:
    def test_fixed_message_lists_every_gap_kind(self) -> None:
        gaps = ManifestSocketGaps(
            socket_mode_disabled=True,
            missing_events=frozenset({"reaction_added"}),
            missing_bot_scopes=frozenset({"im:history"}),
        )
        message = _fixed_message(gaps, "A1")
        assert "enabled Socket Mode" in message
        assert "reaction_added" in message
        assert "im:history" in message
        assert "install-on-team" in message

    def test_an_interactivity_only_fix_says_so_and_names_no_reinstall(self) -> None:
        gaps = ManifestSocketGaps(
            socket_mode_disabled=False,
            missing_events=frozenset(),
            missing_bot_scopes=frozenset(),
            interactivity_disabled=True,
        )

        message = _fixed_message(gaps, "A1")

        assert message == "Fixed manifest — turned Interactivity on."
        assert "Reinstall" not in message

    def test_no_config_token_message_names_the_slot_and_the_manual_route(self) -> None:
        """It cannot list the gaps: reading the manifest is what the missing token authorises.

        The message therefore says what the operator can act on — the `pass` slot
        to fill and the manifest editor to use — rather than inventing a gap list
        nobody measured.
        """
        message = _no_config_token_message("A1")

        assert _CONFIG_TOKEN_REF in message
        assert "https://api.slack.com/apps/A1/app-manifest" in message


# ast-grep-ignore: ac-django-no-pytest-django-db
@pytest.mark.django_db
class TestUserTokenRefCheck:
    """The doctor gains a check for the SECOND messaging ref, not just one."""

    def test_configured_but_unresolvable_user_token_ref_warns(self) -> None:
        _seed({"t3": {**_T3_FULL, "user_token_ref": "team/user-oauth"}})
        with patch("teatree.core.messaging_tokens._read", return_value=""):
            findings = _check_user_token_ref("t3")
        assert [f.level for f in findings] == [Level.WARN]
        assert "user_token_ref" in findings[0].message
        assert "team/user-oauth" in findings[0].message

    def test_resolvable_user_token_ref_is_silent(self) -> None:
        _seed({"t3": {**_T3_FULL, "user_token_ref": "team/user-oauth"}})
        with patch("teatree.core.messaging_tokens._read", return_value="xoxp-U"):
            assert _check_user_token_ref("t3") == []

    def test_unset_user_token_ref_is_silent(self) -> None:
        _seed({"t3": dict(_T3_FULL)})
        assert _check_user_token_ref("t3") == []

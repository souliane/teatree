"""`operators smoke <handle>` walks one person's path and stops at the first check that fails."""

import io
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

from teatree.core.models import ConfigSetting, DeferredQuestion, Ticket
from teatree.operators import onboarding_smoke
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.secret_store.secret_registry import user_secret_id


def _smoke(handle: str) -> tuple[list[str], int]:
    out = io.StringIO()
    with pytest.raises(SystemExit) as failed:
        call_command("operators", "smoke", handle, stdout=out)
    return out.getvalue().splitlines(), int(failed.value.code or 0)


@override_settings(CSRF_TRUSTED_ORIGINS=["https://factory.example.test"])
class TestTheOnboardingSmoke(TestCase):
    def setUp(self) -> None:
        self.backend = MagicMock()
        self.backend.user_id = "U0OWNER"
        self.backend.open_dm.return_value = "D0BO"
        self.enterContext(patch.object(onboarding_smoke, "messaging_from_overlay", return_value=self.backend))
        self.row = Operator.objects.create(gitlab_handle="bo", slack_id="U0BO")

    def plug(self, kind: str) -> None:
        UserSecret.objects.create(
            operator=self.row,
            kind=kind,
            container_id=user_secret_id(kind, "bo", "main" if kind == "claude" else None),
            label="main" if kind == "claude" else "",
            fingerprint="0" * 12,
        )

    def test_a_person_with_every_step_done_passes_every_check_and_leaves_nothing_behind(self) -> None:
        invite("bo")
        self.plug("claude")
        before = (Ticket.objects.count(), DeferredQuestion.objects.count())
        out = io.StringIO()

        call_command("operators", "smoke", "bo", stdout=out)

        lines = out.getvalue().splitlines()
        assert [line.split(":")[0] for line in lines] == [
            "ok   registry",
            "ok   requester",
            "ok   answering",
            "ok   delivery",
            "ok   target",
            "ok   credentials",
        ]
        assert (Ticket.objects.count(), DeferredQuestion.objects.count()) == before

    def test_a_row_nobody_invited_fails_at_the_first_check_and_runs_no_other(self) -> None:
        lines, code = _smoke("bo")

        assert code == 1
        assert len(lines) == 1
        assert lines[0].startswith("FAIL registry")
        assert "operators invite bo" in lines[0]
        self.backend.open_dm.assert_not_called()

    def test_no_ai_credential_fails_the_last_check_and_a_closed_direct_message_the_one_before(self) -> None:
        invite("bo")

        lines, code = _smoke("bo")
        self.backend.open_dm.return_value = ""
        self.plug("claude")
        closed, closed_code = _smoke("bo")

        assert (code, lines[-1].startswith("FAIL credentials")) == (1, True)
        assert (closed_code, closed[-1].startswith("FAIL delivery")) == (1, True)

    @override_settings(CSRF_TRUSTED_ORIGINS=[])
    def test_a_factory_that_names_no_address_to_sign_in_at_fails_before_the_credentials(self) -> None:
        invite("bo")
        self.plug("claude")

        lines, code = _smoke("bo")

        assert code == 1
        assert lines[-1].startswith("FAIL target")
        assert "CSRF_TRUSTED_ORIGINS" in lines[-1]

    @override_settings(ROOT_URLCONF="teatree.urls", CSRF_TRUSTED_ORIGINS=[])
    def test_run_from_the_cli_it_names_the_address_people_sign_in_at(self) -> None:
        ConfigSetting.objects.create(
            scope="",
            key="operator_oauth_apps",
            value={
                "gitlab": {
                    "client_id": "gitlab-client",
                    "client_secret_pass_key": "gitlab/oauth-app",
                    "redirect_uri": "https://factory.example.test/login/oauth/gitlab/callback/",
                }
            },
        )
        invite("bo")
        self.plug("claude")
        out = io.StringIO()

        call_command("operators", "smoke", "bo", stdout=out)

        target = next(line for line in out.getvalue().splitlines() if line.startswith("ok   target"))
        assert target.endswith("https://factory.example.test/dash/me/secrets/")

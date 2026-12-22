"""A person's refused Claude login is signed in again from a card: the sign-in link out, the code back, the login stored."""

import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.credential_health import SourceHealth, set_aside
from teatree.llm.rate_limits import ProbeResponse
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.user_secret import fingerprint
from teatree.task_queues import tasks_setting
from teatree.user_secrets import claude_relogin
from teatree.user_secrets.claude_relogin import CARD_PREFIX, ClaudeLoginRenewalScanner, logins_to_renew, renew
from tests.teatree_secret_writer.test_user_secret import fake_writer

_REFUSED = "sk-ant-oat01-refused-login-canary"
_RENEWED = "sk-ant-oat01-renewed-login-canary"
_STATE = "s7ate"
_SIGN_IN_COMMAND = f"""#!{sys.executable}
import sys
print("Use the url below to sign in:")
print("https://claude.ai/oauth/authorize?code=true&client_id=c1&state={_STATE} ")
sys.stdout.flush()
code = input("Paste code here if prompted > ")
if code != "the-code#{_STATE}":
    print("OAuth error: invalid code")
    sys.exit(1)
print("Your login, valid for one year:")
print("sk-ant-oat01-" + "renewed-login-canary")
"""
_HEALTHY = ProbeResponse(200, {"anthropic-ratelimit-unified-status": "allowed"})


@override_settings(TASKS=tasks_setting())
class ClaudeLoginRenewalTests(TestCase):
    @pytest.fixture(autouse=True)
    def _sign_in_command_on_path(self, tmp_path: Path) -> None:
        command = tmp_path / "claude"
        command.write_text(_SIGN_IN_COMMAND)
        command.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}))

    def setUp(self) -> None:
        Operator.objects.all().delete()
        amy = Operator.objects.create(gitlab_handle="Amy.Doe", slack_id="U0AMY")
        with fake_writer():
            self.login = UserSecret.objects.plug(amy, "claude", "max", _REFUSED, by="amy")
        set_aside(self.login.container_id, SourceHealth.INVALID, now=timezone.now(), value=_REFUSED)

    @contextmanager
    def _sent(self) -> Iterator[tuple[MagicMock, MagicMock]]:
        with (
            fake_writer() as put,
            patch("teatree.llm.rate_limits._httpx_transport", return_value=_HEALTHY),
            patch("teatree.core.owner_dm.card_send.send_owner_question") as said,
            self.captureOnCommitCallbacks(execute=True),
        ):
            yield put, said

    def _answered(self, reply: str, *, via: str = DeferredQuestion.ResolvedVia.SLACK) -> Callable[[float], None]:
        def the_person_replies(_seconds: float) -> None:
            card = DeferredQuestion.objects.get(dedupe_marker__startswith=CARD_PREFIX, answered_at__isnull=True)
            DeferredQuestion.objects.filter(pk=card.pk).update(slack_ts="1700000000.000100")
            card.apply_answer(reply, resolved_via=via)

        return the_person_replies

    def test_a_refused_login_is_signed_in_again_from_the_code_its_person_sends_back(self) -> None:
        ClaudeLoginRenewalScanner().scan()
        ClaudeLoginRenewalScanner().scan()
        assert list(DBTaskResult.objects.values_list("args_kwargs__args", flat=True)) == [[self.login.pk]]

        with self._sent() as (put, said):
            told = renew(self.login, pause=self._answered("the-code#s7ate"))

        assert told == "Your Claude login max works again."
        assert put.call_args.args == ("claude", "Amy.Doe", "max", _RENEWED)
        self.login.refresh_from_db()
        assert self.login.fingerprint == fingerprint(_RENEWED)
        card = DeferredQuestion.objects.get(dedupe_marker__startswith=CARD_PREFIX)
        assert card.applied_at is not None
        assert "https://claude.ai/oauth/authorize?code=true&client_id=c1&state=s7ate" in str(card.evidence)
        assert card.answer_text == ""
        assert set(DeferredQuestionAudit.objects.filter(question=card).values_list("answer_text", flat=True)) <= {""}
        assert said.call_args.args[0] == told

    def test_a_code_of_another_sign_in_or_not_from_its_person_never_reaches_the_command(self) -> None:
        for reply, via in (
            ("the-code#another-sign-in", DeferredQuestion.ResolvedVia.SLACK),
            ("the-code#s7ate", DeferredQuestion.ResolvedVia.AGENT),
        ):
            with self.subTest(via=via), self._sent() as (put, _said):
                told = renew(self.login, pause=self._answered(reply, via=via))

                assert told == "No code from this sign-in came back, so your Claude login max stays out."
                put.assert_not_called()
        self.login.refresh_from_db()
        assert self.login.fingerprint == fingerprint(_REFUSED)

    def test_a_sign_in_nobody_answers_closes_its_card_and_asks_no_second_time(self) -> None:
        with patch.object(claude_relogin, "EXCHANGE", timedelta(0)), self._sent() as (put, _said):
            told = renew(self.login, pause=lambda _seconds: None)

        assert told == "No code from this sign-in came back, so your Claude login max stays out."
        put.assert_not_called()
        card = DeferredQuestion.objects.get(dedupe_marker__startswith=CARD_PREFIX)
        assert (card.answered_at, card.dismissed_at is not None) == (None, True)
        DBTaskResult.objects.all().delete()
        assert logins_to_renew(timezone.now()) == []

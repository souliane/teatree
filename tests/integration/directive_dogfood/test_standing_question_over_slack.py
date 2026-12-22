"""The proof-case words are answered for always by an owner reply on Slack, bound by the real reply scanner."""

from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import DeferredQuestion, DirectiveDispatch, DmContext, PendingChatInjection
from teatree.core.models.directive import Directive
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from tests._owner_channel import OWNER_SLACK_ID
from tests.integration.directive_dogfood.exemplar import PROOF_CASE_TEXT, SCOPE, tick
from tests.teatree_loop.test_question_binding import FakeMessaging, _statement


def _asked() -> Directive:
    call_command("directive", "capture", PROOF_CASE_TEXT, scope=SCOPE)
    directive = Directive.objects.get()
    assert directive.ratify_question is not None
    return directive


def _reply_on_slack(question: DeferredQuestion, *, author: str) -> None:
    assert question.mark_mirrored(channel="D-owner", slack_ts="800.0")
    assert PendingChatInjection.record(
        channel="D-owner",
        slack_ts="900.0",
        text=f"#{question.pk} Always, for new work",
        context=DmContext(user_id=author),
    )
    AskUserQuestionReplyScanner(backend=FakeMessaging(), overlay="", reader=_statement).scan()


class TestTheQuestionOverSlack(TestCase):
    def test_an_owner_reply_on_slack_lets_the_words_be_interpreted(self) -> None:
        directive = _asked()
        question = directive.ratify_question
        _reply_on_slack(question, author=OWNER_SLACK_ID)
        question.refresh_from_db()
        assert question.resolved_via == DeferredQuestion.ResolvedVia.SLACK

        assert tick().action == "interpret_dispatched"

    def test_a_non_owner_reply_on_slack_decides_nothing(self) -> None:
        directive = _asked()
        question = directive.ratify_question
        _reply_on_slack(question, author="U2")
        question.refresh_from_db()
        assert question.is_pending

        assert tick().action == "pending"

        directive.refresh_from_db()
        assert directive.state == Directive.State.CAPTURED
        assert directive.ratify_question.pk == question.pk
        assert not DirectiveDispatch.objects.exists()

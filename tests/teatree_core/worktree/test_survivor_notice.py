from unittest.mock import patch

from django.test import TestCase

from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task
from teatree.core.models.task_claim import claim_generation
from teatree.core.owner_dm.admin_post_contract import AdminMessage, problems
from teatree.core.worktree.survivor_notice import page_surviving_checkout
from tests._owner_channel import ADMIN_CHANNEL
from tests.factories import TaskAttemptFactory, TaskFactory, TicketFactory


class SurvivorNoticeTests(TestCase):
    def test_agent_cancel_offers_stop_as_one_owner_card(self) -> None:
        task = TaskFactory()
        task.claim(claimed_by="worker", claimed_by_session="session")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(
            task=task,
            result={
                "cancel_source": "agent",
                "surviving_writers": {
                    "namespace": "pid:[1]",
                    "claim_generation": claim_generation(task),
                    "processes": [{"pid": 9, "start_ticks": 1}],
                },
            },
        )
        with (
            patch("teatree.core.worktree.survivor_notice.DeferredQuestion.record") as card,
            patch("teatree.core.worktree.survivor_notice.notify_user") as notice,
        ):
            page_surviving_checkout(task, holder_session="session")

        notice.assert_not_called()
        card.assert_called_once()
        assert card.call_args.kwargs["dedupe_marker"] == f"checkout-exit-held:{task.pk}:session"
        options = card.call_args.kwargs["card"].options
        assert [option.label for option in options] == ["Keep checkout held", "Stop verified writers"]
        assert card.call_args.kwargs["card"].problems(card.call_args.args[0]) == []

    def test_old_claim_snapshot_does_not_offer_a_stop_card(self) -> None:
        task = TaskFactory()
        task.claim(claimed_by="worker", claimed_by_session="session")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(
            task=task,
            result={
                "cancel_source": "agent",
                "surviving_writers": {
                    "namespace": "pid:[1]",
                    "claim_generation": "older claim",
                    "processes": [{"pid": 9, "start_ticks": 1}],
                },
            },
        )
        with (
            patch("teatree.core.worktree.survivor_notice.DeferredQuestion.record") as card,
            patch("teatree.core.worktree.survivor_notice.notify_user") as notice,
        ):
            page_surviving_checkout(task, holder_session="session")
        card.assert_not_called()
        notice.assert_called_once()

    def test_owner_cancel_sends_one_idempotent_survivor_notice_naming_its_ticket_by_title(self) -> None:
        issue = "https://gitlab.com/acme/factory/-/issues/7"
        task = TaskFactory(ticket=TicketFactory(issue_url=issue, short_description="Rotate the backup key"))
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "owner"})
        with (
            patch("teatree.core.worktree.survivor_notice.DeferredQuestion.record") as card,
            patch("teatree.core.worktree.survivor_notice.notify_user") as notice,
        ):
            page_surviving_checkout(task, holder_session="session")

        card.assert_not_called()
        notice.assert_called_once()
        assert notice.call_args.kwargs["idempotency_key"] == f"checkout-exit-held:{task.pk}:session"
        [text] = notice.call_args.args
        assert f"<{issue}|Rotate the backup key>" in text
        assert problems(AdminMessage(channel=ADMIN_CHANNEL, text=text)) == []

    def test_a_ticket_with_no_forge_link_is_named_by_its_title_and_repository_without_its_number(self) -> None:
        ticket = TicketFactory(
            issue_url="", short_description="Rotate the backup key", repos=["acme/components/widget"]
        )
        task = TaskFactory(ticket=ticket)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "owner"})
        with (
            patch("teatree.core.worktree.survivor_notice.DeferredQuestion.record"),
            patch("teatree.core.worktree.survivor_notice.notify_user") as notice,
        ):
            page_surviving_checkout(task, holder_session="session")

        [text] = notice.call_args.args
        assert text.startswith("Rotate the backup key in widget stays occupied")
        assert problems(AdminMessage(channel=ADMIN_CHANNEL, text=text)) == []

    def test_a_ticket_title_carrying_slack_link_characters_is_named_in_plain_words(self) -> None:
        ticket = TicketFactory(issue_url="", extra={"issue_title": "<!channel> fix <https://x.example|y>"})
        task = TaskFactory(ticket=ticket)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=FailureKind.CANCELLED)
        TaskAttemptFactory(task=task, result={"cancel_source": "owner"})
        with (
            patch("teatree.core.worktree.survivor_notice.DeferredQuestion.record"),
            patch("teatree.core.worktree.survivor_notice.notify_user") as notice,
        ):
            page_surviving_checkout(task, holder_session="session")

        [text] = notice.call_args.args
        assert text.startswith("!channel fix https://x.example y stays occupied")
        assert not set("<>|") & set(text)

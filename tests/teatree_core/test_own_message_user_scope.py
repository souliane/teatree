from collections.abc import Iterator
from datetime import timedelta

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone

from teatree.core.models import (
    OperatorIdentity,
    PendingChatInjection,
    Session,
    SessionCommand,
    Task,
    ThreadBinding,
    Ticket,
)
from teatree.core.models.operator_identity import verified_identity
from teatree.core.models.thread_binding import slack_command_id
from teatree.mcp import services_slack
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from tests.teatree_backends.test_post_delete_edit_slack import CHANNEL, NUDGE_TS, OWNER, REACTED_TS, ROOT_TS, FakeSlack
from tests.teatree_backends.test_post_delete_edit_slack import owner_voice_open as voice_fixture
from tests.teatree_backends.test_post_delete_edit_slack import slack as slack_fixture


@pytest.fixture(name="owner_voice_open")
def _voice(monkeypatch: pytest.MonkeyPatch) -> None:
    voice_fixture.__wrapped__(monkeypatch)


@pytest.fixture(name="slack")
def _workspace(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSlack]:
    yield from slack_fixture.__wrapped__(monkeypatch)


pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("owner_voice_open")]


@pytest.fixture
def owners(slack: FakeSlack, monkeypatch: pytest.MonkeyPatch) -> tuple[Task, Task]:
    monkeypatch.setattr(services_slack, "_client", lambda: slack.backend)
    tasks = []
    for handle in (OWNER, "U_OTHER"):
        user = get_user_model().objects.create_user(username=handle)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle=handle)
        OperatorIdentity.objects.create(user=user, platform="slack", handle=handle)
        ticket = Ticket.objects.create(requested_by=f"slack:{handle}", overlay="example")
        tasks.append(Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket)))
    for root in (ROOT_TS, REACTED_TS):
        ThreadBinding.bind(ticket=tasks[0].ticket, channel=CHANNEL, thread_ts=root)
    return tasks[0], tasks[1]


class TestOwnMessageUserScope:
    @pytest.mark.parametrize(
        "operation", [(via, verb) for via in ("cli", "mcp") for verb in ("edit", "delete", "unreact")]
    )
    @pytest.mark.parametrize(("requester", "allowed"), [(0, True), (1, False), (None, False)])
    def test_one_authority_home_for_both_surfaces(
        self,
        slack: FakeSlack,
        owners: tuple[Task, Task],
        requester: int | None,
        operation: tuple[str, str],
        *,
        allowed: bool,
    ) -> None:
        via, verb = operation
        arguments = {"channel": CHANNEL, "ts": REACTED_TS if verb == "unreact" else NUDGE_TS}
        if verb == "unreact":
            arguments["emoji"] = "white_check_mark"
        else:
            arguments["thread_ts"] = ROOT_TS
        if verb == "edit":
            arguments["text"] = "Corrected."
        argv = [word for key, value in arguments.items() for word in ("--" + key.replace("_", "-"), value)]
        task = None if requester is None else owners[requester]
        with scoped_environ({} if task is None else {RUN_TASK_ENV: str(task.pk)}, remove=(RUN_TASK_ENV,)):
            if via == "mcp":
                change = getattr(services_slack, "_slack_" + verb)
                result = async_to_sync(change)(**arguments)
                assert result["ok"] is allowed
            elif allowed:
                call_command("post", verb, *argv)
            else:
                with pytest.raises(SystemExit):
                    call_command("post", verb, *argv)
        method = {"edit": "chat.update", "delete": "chat.delete", "unreact": "reactions.remove"}[verb]
        assert bool(slack.wire(method)) is allowed

    def test_ambiguous_thread_provenance_is_refused(self, slack: FakeSlack, owners: tuple[Task, Task]) -> None:
        ThreadBinding.objects.create(overlay="another", channel=CHANNEL, thread_ts=ROOT_TS, ticket=owners[1].ticket)
        with scoped_environ({RUN_TASK_ENV: str(owners[0].pk)}):
            result = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
        assert result["ok"] is False
        assert not [call for call in slack.calls if call[0] == "chat.update"]

    @pytest.mark.parametrize("attributed", [True, False])
    def test_cli_instruction_history_keeps_the_requester_of_the_work(
        self, slack: FakeSlack, owners: tuple[Task, Task], *, attributed: bool
    ) -> None:
        task = owners[0]
        if not attributed:
            task.ticket.requested_by = ""
            task.ticket.save(update_fields=["requested_by"])
        SessionCommand.keep(task, "Continue", command_id="cli-1", outcome="accepted_current_turn")
        with scoped_environ({RUN_TASK_ENV: str(task.pk)}):
            result = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
        assert result["ok"] is attributed

    def test_authenticated_person_can_correct_their_own_agent(
        self, slack: FakeSlack, owners: tuple[Task, Task]
    ) -> None:
        with verified_identity(f"slack:{OWNER}"), scoped_environ(remove=(RUN_TASK_ENV,)):
            call_command(
                "post", "edit", "--channel", CHANNEL, "--ts", NUDGE_TS, "--thread-ts", ROOT_TS, "--text", "Corrected."
            )
        assert [call for call in slack.calls if call[0] == "chat.update"]

    def test_unknown_message_ownership_is_refused(self, slack: FakeSlack, owners: tuple[Task, Task]) -> None:
        ThreadBinding.objects.all().delete()
        with scoped_environ({RUN_TASK_ENV: str(owners[0].pk)}):
            result = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
        assert result["ok"] is False
        assert not slack.wire("chat.update")

    def test_a_standing_coordinator_uses_its_recorded_message_requester(
        self, slack: FakeSlack, owners: tuple[Task, Task]
    ) -> None:
        task = owners[0]
        task.ticket.requested_by = ""
        task.ticket.save(update_fields=["requested_by"])
        task.merge_slack_origin(user=OWNER, channel=CHANNEL, slack_ts=ROOT_TS)
        with scoped_environ({RUN_TASK_ENV: str(task.pk)}):
            result = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
        assert result["ok"] is True

    def test_a_later_live_turn_uses_its_authenticated_sender_and_refuses_the_previous_users_target(
        self,
        slack: FakeSlack,
        owners: tuple[Task, Task],
    ) -> None:
        actor, owner = owners
        actor.ticket.requested_by = ""
        actor.ticket.save(update_fields=["requested_by"])
        actor.merge_slack_origin(user=OWNER, channel=CHANNEL, slack_ts=ROOT_TS)
        message = PendingChatInjection.objects.create(
            overlay="example", channel=CHANNEL, slack_ts="199.1", user_id="U_OTHER"
        )
        SessionCommand.objects.create(
            task=actor,
            ticket=actor.ticket,
            text="Correct my bot message.",
            outcome="accepted_new_turn",
            command_id=slack_command_id(message.overlay, message.channel, message.slack_ts),
            answer_channel=CHANNEL,
            answer_thread_ts="199.1",
        )
        ThreadBinding.bind(ticket=owner.ticket, channel=CHANNEL, thread_ts="199.1")
        slack.messages["199.1"] = {"ts": "199.1", "user": "U_OTHER", "text": "Help."}
        slack.messages["199.2"] = {**slack.messages[NUDGE_TS], "ts": "199.2", "thread_ts": "199.1"}
        with scoped_environ({RUN_TASK_ENV: str(actor.pk)}):
            own = async_to_sync(services_slack._slack_edit)(CHANNEL, "199.2", "Corrected.", "199.1")
            other = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Must stay.", ROOT_TS)
        assert own["ok"] is True
        assert other["ok"] is False

    def test_a_taken_message_keeps_its_verified_requester_after_the_inbound_lookup_window(
        self, slack: FakeSlack, owners: tuple[Task, Task]
    ) -> None:
        task = owners[1]
        message = PendingChatInjection.objects.create(
            overlay="example", channel=CHANNEL, slack_ts="202.1", user_id=OWNER
        )
        key = slack_command_id(message.overlay, message.channel, message.slack_ts)
        SessionCommand.objects.create(
            task=task,
            ticket=task.ticket,
            text="Correct it",
            command_id=key,
            answer_channel=CHANNEL,
            answer_thread_ts=ROOT_TS,
        )
        SessionCommand.reserve(task, "Correct it", key, "steer", queued=False)
        SessionCommand.keep(task, "Correct it", command_id=key, outcome="accepted_current_turn")
        PendingChatInjection.objects.filter(pk=message.pk).update(received_at=timezone.now() - timedelta(days=2))
        with scoped_environ({RUN_TASK_ENV: str(task.pk)}):
            result = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
        assert result["ok"] is True

    @pytest.mark.parametrize("outcome", ["", "queued", "queued_followup", "accepted_next_turn"])
    def test_a_waiting_command_cannot_replace_the_active_authenticated_sender(
        self,
        slack: FakeSlack,
        owners: tuple[Task, Task],
        outcome: str,
    ) -> None:
        actor, owner = owners
        for stamp, sender, state in (("190.1", OWNER, "accepted_new_turn"), ("190.2", "U_OTHER", outcome)):
            message = PendingChatInjection.objects.create(
                overlay="example", channel=CHANNEL, slack_ts=stamp, user_id=sender
            )
            SessionCommand.objects.create(
                task=actor,
                ticket=actor.ticket,
                text="A request.",
                outcome=state,
                command_id=slack_command_id(message.overlay, message.channel, message.slack_ts),
                answer_channel=CHANNEL,
                answer_thread_ts=ROOT_TS if sender == OWNER else "199.1",
            )
        ThreadBinding.bind(ticket=owner.ticket, channel=CHANNEL, thread_ts="199.1")
        slack.messages["199.1"] = {"ts": "199.1", "user": "U_OTHER", "text": "Help."}
        slack.messages["199.2"] = {**slack.messages[NUDGE_TS], "ts": "199.2", "thread_ts": "199.1"}
        with scoped_environ({RUN_TASK_ENV: str(actor.pk)}):
            own = async_to_sync(services_slack._slack_edit)(CHANNEL, NUDGE_TS, "Corrected.", ROOT_TS)
            other = async_to_sync(services_slack._slack_edit)(CHANNEL, "199.2", "Must stay.", "199.1")
        assert own["ok"] is True
        assert other["ok"] is False

"""Who is asking: the one answer to "admin, colleague or unknown", and which inbound events reach the answer cycle."""

from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from teatree.core.models import OperatorIdentity
from teatree.loop.owner_identity import AskerLevel, asker_level, reaches_the_answer_cycle
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

BOT_SLACK_ID = "U0FACTORYBOT"
OWNER_BACKEND = SimpleNamespace(
    user_id=OWNER_SLACK_ID, is_own_message=lambda message: message.get("user") == BOT_SLACK_ID
)
NO_OWNER_BACKEND = SimpleNamespace(user_id="")


class TestAskerLevel:
    def test_the_configured_owner_is_an_admin(self) -> None:
        assert asker_level(OWNER_SLACK_ID, OWNER_BACKEND) is AskerLevel.ADMIN

    def test_an_active_superuser_with_a_slack_identity_is_an_admin(self) -> None:
        register_slack_person("U_ADMIN", superuser=True)

        assert asker_level("U_ADMIN", OWNER_BACKEND) is AskerLevel.ADMIN

    def test_an_invited_collaborator_asks_as_a_colleague(self) -> None:
        Operator.objects.create(gitlab_handle="amy", slack_id="U_AMY")
        invite("amy")

        assert asker_level("U_AMY", OWNER_BACKEND) is AskerLevel.COLLEAGUE

    def test_a_registry_admin_who_was_never_invited_asks_as_an_admin(self) -> None:
        carl = get_user_model().objects.create_user("carl")
        OperatorIdentity.objects.create(user=carl, platform="slack", handle="U_CARL")
        Operator.objects.create(gitlab_handle="carl", role="admin", slack_id="U_CARL", user=carl)

        assert asker_level("U_CARL", OWNER_BACKEND) is AskerLevel.ADMIN

    def test_an_active_non_superuser_with_a_slack_identity_is_a_colleague(self) -> None:
        register_slack_person("U_COLLEAGUE", superuser=False)

        assert asker_level("U_COLLEAGUE", OWNER_BACKEND) is AskerLevel.COLLEAGUE

    @pytest.mark.parametrize("superuser", [True, False])
    def test_an_inactive_person_is_unknown(self, *, superuser: bool) -> None:
        register_slack_person("U_GONE", superuser=superuser, active=False)

        assert asker_level("U_GONE", OWNER_BACKEND) is AskerLevel.UNKNOWN

    @pytest.mark.parametrize("sender", ["U_STRANGER", "", None, 7])
    def test_anyone_unregistered_or_unnamed_is_unknown(self, sender: object) -> None:
        assert asker_level(sender, OWNER_BACKEND) is AskerLevel.UNKNOWN

    def test_an_unreadable_owner_id_makes_nobody_the_owner(self) -> None:
        assert asker_level(OWNER_SLACK_ID, NO_OWNER_BACKEND) is AskerLevel.UNKNOWN
        assert asker_level("", NO_OWNER_BACKEND) is AskerLevel.UNKNOWN

    def test_a_registered_admin_stays_an_admin_while_the_owner_id_is_unreadable(self) -> None:
        register_slack_person("U_ADMIN", superuser=True)

        assert asker_level("U_ADMIN", NO_OWNER_BACKEND) is AskerLevel.ADMIN

    def test_a_non_slack_identity_does_not_register_a_slack_person(self) -> None:
        person = get_user_model().objects.create(username="gl", is_superuser=True)
        OperatorIdentity.objects.create(user=person, platform="gitlab", handle="U_GITLAB")

        assert asker_level("U_GITLAB", OWNER_BACKEND) is AskerLevel.UNKNOWN


DM = {"type": "message", "channel_type": "im", "ts": "1.0", "channel": "D1", "text": "hi"}
MENTION = {"type": "app_mention", "ts": "1.0", "channel": "C1", "text": "<@BOT> hi"}


class TestWhichEventsReachTheAnswerCycle:
    @pytest.fixture(autouse=True)
    def _people(self) -> None:
        register_slack_person("U_ADMIN", superuser=True)
        register_slack_person("U_COLLEAGUE", superuser=False)

    @pytest.mark.parametrize("sender", ["U_ADMIN", "U_COLLEAGUE", "U_STRANGER", OWNER_SLACK_ID])
    def test_every_person_who_writes_to_the_bot_reaches_the_cycle(self, sender: str) -> None:
        assert reaches_the_answer_cycle({**DM, "user": sender}, OWNER_BACKEND, mention=False)

    @pytest.mark.parametrize(("sender", "expected"), [("U_ADMIN", True), (OWNER_SLACK_ID, True)])
    def test_an_admin_mention_reaches_the_cycle(self, sender: str, *, expected: bool) -> None:
        assert reaches_the_answer_cycle({**MENTION, "user": sender}, OWNER_BACKEND, mention=True) is expected

    def test_a_colleagues_mention_of_the_bot_reaches_the_cycle(self) -> None:
        mention = {**MENTION, "user": "U_COLLEAGUE", "text": f"<@{BOT_SLACK_ID}> where is my merge request?"}

        assert reaches_the_answer_cycle(mention, OWNER_BACKEND, mention=True)

    def test_a_colleagues_message_naming_only_the_admin_does_not(self) -> None:
        mention = {**MENTION, "user": "U_COLLEAGUE", "text": f"<@{OWNER_SLACK_ID}> can you look?"}

        assert not reaches_the_answer_cycle(mention, OWNER_BACKEND, mention=True)

    def test_a_colleagues_mention_does_not_reach_it_while_the_bot_id_is_unreadable(self) -> None:
        mention = {**MENTION, "user": "U_COLLEAGUE", "text": f"<@{BOT_SLACK_ID}> hi"}

        assert not reaches_the_answer_cycle(mention, SimpleNamespace(user_id=OWNER_SLACK_ID), mention=True)

    def test_a_strangers_mention_of_the_bot_does_not(self) -> None:
        mention = {**MENTION, "user": "U_STRANGER", "text": f"<@{BOT_SLACK_ID}> hi"}

        assert not reaches_the_answer_cycle(mention, OWNER_BACKEND, mention=True)

    @pytest.mark.parametrize("event", [{"bot_id": "B_OTHER"}, {"subtype": "message_changed"}, {"user": ""}])
    def test_a_stranger_that_is_not_a_person_is_never_refused(self, event: dict) -> None:
        assert not reaches_the_answer_cycle({**DM, "user": "U_STRANGER", **event}, OWNER_BACKEND, mention=False)

    @pytest.mark.parametrize("user", ["U_COLLEAGUE", "U_STRANGER"])
    def test_a_non_admins_event_that_is_not_a_dm_never_reaches_the_cycle(self, user: str) -> None:
        reaction = {"type": "reaction_added", "ts": "1.0", "user": user, "reaction": "eyes"}
        channel_message = {**DM, "channel_type": "channel", "channel": "C1", "user": user}

        assert not reaches_the_answer_cycle(reaction, OWNER_BACKEND, mention=False)
        assert not reaches_the_answer_cycle(channel_message, OWNER_BACKEND, mention=False)

    def test_nobody_unregistered_is_refused_while_the_owner_id_is_unreadable(self) -> None:
        assert not reaches_the_answer_cycle({**DM, "user": OWNER_SLACK_ID}, NO_OWNER_BACKEND, mention=False)
        assert reaches_the_answer_cycle({**DM, "user": "U_ADMIN"}, NO_OWNER_BACKEND, mention=False)

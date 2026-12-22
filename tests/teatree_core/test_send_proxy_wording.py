"""route_send screens every send by who reads it: a chat colleagues read, a forge write unless it is the owner's."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import DeferredQuestion, OperatorIdentity
from teatree.core.send_proxy import SendChannel, SendRequest, route_send
from tests._declared_repos import declaring, entry

_TEXT = "Please review: the factory now reads every row"


def _sends() -> dict[str, SendRequest]:
    return {
        "a colleague's direct conversation": SendRequest(SendChannel.SLACK, "D_COLLEAGUE", _TEXT, "notify_user"),
        "the owner's own conversation": SendRequest(
            SendChannel.SLACK, "D_OWNER", _TEXT, "notify_user", is_self_dm=True
        ),
        "the admin card channel": SendRequest(SendChannel.SLACK, "C_ADMINS", _TEXT, "notify_user"),
        "an admin's own conversation": SendRequest(SendChannel.SLACK, "U_ADMIN", _TEXT, "notify_user"),
        "a reply on an unknown surface": SendRequest(SendChannel.OTHER, "other:thread", _TEXT, "reply"),
        "an undeclared repository": SendRequest(
            SendChannel.GITHUB, "github:acme/undeclared", _TEXT, "write_issue", about="acme/undeclared"
        ),
        "the owner's own repository": SendRequest(
            SendChannel.GITHUB, "github:souliane/teatree", _TEXT, "write_issue", about="souliane/teatree"
        ),
    }


class TestRouteSendScreensEverySendByItsReaders(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        self.enterContext(declaring([entry("teatree", "souliane/teatree", forge="github")]))
        self.enterContext(patch("teatree.core.notify_targets.admin_card_channel", return_value="C_ADMINS"))
        admin = get_user_model().objects.create_superuser(username="admin", email="", password="unused")
        OperatorIdentity.objects.create(user=admin, platform="slack", handle="U_ADMIN")

    def test_only_what_the_owner_and_the_admins_read_takes_the_text_naming_the_machinery(self) -> None:
        allowed = {name: route_send(request).allowed for name, request in _sends().items()}

        assert allowed == {
            "a colleague's direct conversation": False,
            "the owner's own conversation": True,
            "the admin card channel": True,
            "an admin's own conversation": True,
            "a reply on an unknown surface": False,
            "an undeclared repository": False,
            "the owner's own repository": True,
        }

    def test_a_held_send_waits_for_the_owner_only_when_an_order_can_name_its_target(self) -> None:
        untargeted = route_send(SendRequest(SendChannel.SLACK, "D_COLLEAGUE", _TEXT, "notify_user"))
        waiting = DeferredQuestion.objects.count()
        route_send(SendRequest(SendChannel.SLACK, "C_TEAM", _TEXT, "review_request_post", target="acme/product!7"))

        assert (untargeted.allowed, waiting, DeferredQuestion.objects.count()) == (False, 0, 1)

"""A card that blocks a ticket on a person is posted whatever number of its kind are open."""

import itertools
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

from django.test import TestCase

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD, admin_channel_set
from tests.conformance._src_tree import SRC_DIR

_CREDENTIALS = replace(OWNER_CARD, decision=AdminDecision.CREDENTIALS)
_OPEN_POSTED = 4


def _backend() -> MagicMock:
    stamps = (f"1700000000.{n:06d}" for n in itertools.count(1))
    backend = MagicMock()
    backend.user_id = "U_ME"
    backend.open_dm.side_effect = lambda user: f"D-{user}"
    backend.post_message.side_effect = lambda **_kwargs: {"ok": True, "ts": next(stamps)}
    backend.get_permalink.return_value = "https://slack.example/archives/C/p1"
    return backend


class TestACardIsPostedWhateverNumberOfItsKindAreOpen(TestCase):
    def test_a_new_credentials_card_posts_with_four_others_open_and_posted(self) -> None:
        self.enterContext(admin_channel_set())
        for number in range(_OPEN_POSTED):
            DeferredQuestion.record(
                f"May the factory read secret {number}?",
                card=_CREDENTIALS,
                composed=True,
                dedupe_marker=f"credentials:{number}",
                slack_channel=ADMIN_CHANNEL,
                slack_ts=f"1699999999.{number:06d}",
            )
        waiting = DeferredQuestion.record(
            "Where do the test logins come from?", card=_CREDENTIALS, composed=True, dedupe_marker="credentials:new"
        )
        backend = _backend()

        drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        waiting.refresh_from_db()
        assert waiting.slack_ts
        assert backend.post_message.call_count == 1


def test_no_code_path_reads_a_per_kind_open_card_count() -> None:
    removed = ("MAX_OPEN_PER_KIND", "within_the_open_limit", "open_limit_hold", "UNLIMITED_KINDS")

    found = {
        path.name
        for path in Path(SRC_DIR).rglob("*.py")
        if any(name in path.read_text(encoding="utf-8") for name in removed)
    }

    assert found == set()

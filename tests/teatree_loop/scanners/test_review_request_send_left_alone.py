# test-path: cross-cutting — the review-request sender scanner, a refused start record and the deployment mode.
"""A review request the sender leaves alone says why; the owner's own are asked for whatever their age."""

import datetime as dt
import os
from dataclasses import dataclass
from unittest.mock import patch

from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import refuse_start_forever
from teatree.deployment_mode import MODE_SETTING
from tests.teatree_loop.scanners.test_review_request_send import (
    _OVERLAY,
    _URL,
    _followup_pass,
    _Forge,
    _mr,
    _ready_ticket,
    _SenderCase,
    _verdicts,
    _world,
)

_DEFERRED = "review_request.send_deferred"


@dataclass
class _NoPushTime(_Forge):
    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime | None:
        _ = (slug, pr_id)
        return None


class TestAMergeRequestLeftAloneSaysWhy(_SenderCase):
    def _pass(self) -> list[tuple[str, str]]:
        with patch.dict(os.environ, {MODE_SETTING: "personal"}), _world(self.slack, self.forge):
            return _verdicts(_followup_pass(self.forge, self.slack))

    def _asked(self) -> list[tuple[str, str]]:
        with _world(self.slack, self.forge):
            return _verdicts(_followup_pass(self.forge, self.slack))

    def test_an_own_merge_request_with_no_push_for_weeks_is_still_asked_for(self) -> None:
        self.forge.idle_days = {7: 40}
        _ready_ticket()

        assert self._asked() == [("review_request.sent", "")]
        assert self.slack.posts

    def test_one_whose_push_time_cannot_be_read_is_still_asked_for(self) -> None:
        self.forge = _NoPushTime(user="alice", my_prs=[_mr()])
        _ready_ticket()

        assert self._asked() == [("review_request.sent", "")]

    def test_one_the_owner_keeps_the_factory_off_is_reported_held(self) -> None:
        _ready_ticket()
        refuse_start_forever(Ticket.objects.create(overlay=_OVERLAY, issue_url=_URL), by="owner")

        assert self._pass() == [(_DEFERRED, "start_hold")]
        assert self.slack.posts == []

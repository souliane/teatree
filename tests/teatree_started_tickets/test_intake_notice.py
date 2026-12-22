"""A hold on intake is said once where the owner reads it, and an issue passed over for a day gets one status note."""

import datetime as dt
import re
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from teatree.config import UserSettings
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import BotPing, ConfigSetting, UnclaimedIntakeCandidate
from teatree.core.overlay_loader import get_overlay
from teatree.forge_writes import audit_link
from teatree.loop.domain_optional_scanner_jobs import _issue_implementer_jobs_for_overlay
from teatree.loop.preset_resolution import owner_zone
from teatree.ops.models import IntakeWaitingNote
from teatree.started_tickets.intake_notice import NOTES_PER_PASS, IntakeNoticeScanner
from tests._intake_kit import BILLINGAPI, BILLINGAPI_ISSUE, OVERLAY, busy, owner_transport, set_posture, started

_DAY = 23
_WRITE_SQL = re.compile(r"^(SAVEPOINT|RELEASE|ROLLBACK|BEGIN|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)


def _at(hour: int, *, day: int = _DAY) -> dt.datetime:
    return dt.datetime(2026, 10, day, hour, 0, tzinfo=owner_zone())


def _waiting(number: int, *, waited_hours: float, at: dt.datetime | None = None) -> UnclaimedIntakeCandidate:
    seen = (at or _at(10)) - dt.timedelta(hours=waited_hours)
    return UnclaimedIntakeCandidate.objects.create(
        overlay=OVERLAY, issue_url=BILLINGAPI_ISSUE.format(number), title=f"issue {number}", first_seen_at=seen
    )


def _host(*, colleagues: tuple[str, ...] = ()) -> MagicMock:
    host = MagicMock(spec=CodeHostBackend)
    host.get_repo.return_value = {"id": 42}
    host.current_user.return_value = "owner"
    host.repo_for_issue_url.return_value = BILLINGAPI
    host.get_issue.side_effect = lambda url: {
        "web_url": url,
        "author": {"username": "colleague" if url in colleagues else "owner"},
    }
    host.post_issue_comment.return_value = {"id": 4711}
    return host


def _scan(host: MagicMock, at: dt.datetime, *, limit: int = 2) -> None:
    assert IntakeNoticeScanner(host=host, overlay_name=OVERLAY, limit=limit, clock=lambda: at).scan() == []


def _posted_urls(host: MagicMock) -> list[str]:
    return [call.kwargs["issue_url"] for call in host.post_issue_comment.call_args_list]


class _NoticeCase(TestCase):
    def setUp(self) -> None:
        self.addCleanup(audit_link._pending.reset, audit_link._pending.set(()))
        set_posture("allow")
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{BILLINGAPI}"])
        self.enterContext(patch("teatree.hooks._repo_visibility.slug_visibility", return_value=None))
        self.transport = owner_transport(self)
        busy(1)
        busy(2)


class TestTheOwnerHearsOfAHoldOnce(_NoticeCase):
    def test_one_message_across_passes_once_the_hold_is_older_than_the_grace(self) -> None:
        _waiting(61, waited_hours=1)
        host = _host()

        for hour in (10, 11, 13, 14):
            _scan(host, _at(hour))

        [ping] = BotPing.objects.filter(idempotency_key__startswith=f"intake-hold:{OVERLAY}:")
        text = self.transport.post_message.call_args.kwargs["text"]
        assert (ping.status, self.transport.post_message.call_count) == (BotPing.Status.SENT, 1)
        assert "2 started ticket(s) or claims hold the 2 intake slot(s)" in text
        assert BILLINGAPI_ISSUE.format(61) in text

    def test_a_ticket_with_no_issue_holding_a_slot_is_named_in_plain_text_not_as_a_link(self) -> None:
        no_issue = busy(None)
        _waiting(61, waited_hours=1)
        host = _host()

        for hour in (10, 13):
            _scan(host, _at(hour), limit=3)

        text = self.transport.post_message.call_args.kwargs["text"]
        seat = f"ticket {no_issue.pk}"
        assert "3 started ticket(s) or claims hold the 3 intake slot(s)" in text
        assert seat in text
        assert not any(f"{opening}{seat}" in text for opening in ("<", "|", "(", "["))

    def test_a_hold_for_started_work_names_the_ticket_that_moves_on_first(self) -> None:
        idle = started(3)
        _waiting(61, waited_hours=1)
        host = _host()

        for hour in (10, 13):
            _scan(host, _at(hour), limit=5)

        text = self.transport.post_message.call_args.kwargs["text"]
        assert "move on before new intake" in text
        assert "Started work goes first:" in text
        assert idle.issue_url in text
        assert "Holding the slots" not in text

    def test_quiet_hours_defer_the_message_to_the_morning(self) -> None:
        _waiting(61, waited_hours=1, at=_at(20))
        host = _host()

        _scan(host, _at(20))
        _scan(host, _at(23))
        assert self.transport.post_message.call_count == 0
        _scan(host, _at(9, day=_DAY + 1))

        assert self.transport.post_message.call_count == 1

    def test_a_hold_that_ended_and_began_again_is_said_again(self) -> None:
        candidate = _waiting(61, waited_hours=1)
        host = _host()
        _scan(host, _at(10))
        _scan(host, _at(13))

        candidate.delete()
        _scan(host, _at(14))
        _waiting(62, waited_hours=1, at=_at(15))
        _scan(host, _at(15))
        _scan(host, _at(18))

        assert self.transport.post_message.call_count == 2

    def test_a_failed_send_is_retried_on_the_next_pass(self) -> None:
        _waiting(61, waited_hours=1)
        host = _host()
        _scan(host, _at(10))
        self.transport.post_message.return_value = {"ok": False, "error": "ratelimited"}
        _scan(host, _at(13))
        self.transport.post_message.return_value = {"ok": True, "ts": "1800000000.000200"}

        _scan(host, _at(14))

        assert (
            BotPing.objects.filter(
                idempotency_key__startswith=f"intake-hold:{OVERLAY}:", status=BotPing.Status.SENT
            ).count()
            == 1
        )


class TestAStarvedIssueGetsOneNote(_NoticeCase):
    def test_an_issue_that_has_waited_less_than_a_day_is_not_noted(self) -> None:
        _waiting(61, waited_hours=5)
        host = _host()

        _scan(host, _at(10))

        assert host.post_issue_comment.call_count == 0

    def test_a_preset_that_holds_ticket_notes_posts_nothing_but_still_tells_the_owner(self) -> None:
        set_posture("forbid")
        _waiting(61, waited_hours=30)
        host = _host()

        _scan(host, _at(10))
        _scan(host, _at(13))

        assert host.post_issue_comment.call_count == 0
        assert IntakeWaitingNote.objects.count() == 0
        assert self.transport.post_message.call_count == 1

    def test_a_colleagues_issue_is_refused_once_and_named_in_the_message(self) -> None:
        url = BILLINGAPI_ISSUE.format(61)
        _waiting(61, waited_hours=30)
        host = _host(colleagues=(url,))

        _scan(host, _at(10))
        _scan(host, _at(13))

        assert host.post_issue_comment.call_count == 0
        assert host.get_issue.call_count == 1
        assert IntakeWaitingNote.objects.get(issue_url=url).refused
        assert url in self.transport.post_message.call_args.kwargs["text"]

    def test_the_first_pass_notes_only_the_oldest_issues_up_to_the_cap(self) -> None:
        for number in range(1, 6):
            _waiting(number, waited_hours=24 + number)
        host = _host()

        _scan(host, _at(10))
        first = _posted_urls(host)
        _scan(host, _at(11))

        assert NOTES_PER_PASS == 3
        assert first == [BILLINGAPI_ISSUE.format(number) for number in (5, 4, 3)]
        assert _posted_urls(host)[3:] == [BILLINGAPI_ISSUE.format(number) for number in (2, 1)]

    def test_a_read_error_on_the_issue_is_retried_and_never_recorded_as_a_refusal(self) -> None:
        url = BILLINGAPI_ISSUE.format(61)
        _waiting(61, waited_hours=30)
        host = _host()
        host.get_issue.side_effect = [RuntimeError("timeout"), {"web_url": url, "author": {"username": "owner"}}]

        _scan(host, _at(10))
        assert IntakeWaitingNote.objects.count() == 0
        _scan(host, _at(11))

        assert _posted_urls(host) == [url]
        assert IntakeWaitingNote.objects.get().refused == ""

    def test_a_forge_error_leaves_no_row_logs_its_traceback_and_the_next_pass_retries(self) -> None:
        _waiting(61, waited_hours=30)
        host = _host()
        host.post_issue_comment.side_effect = [RuntimeError("forge down"), {"id": 4712}]

        with self.assertLogs("teatree.started_tickets.intake_notice", level="ERROR") as logged:
            _scan(host, _at(10))
        assert [type(record.exc_info[1]) for record in logged.records if record.exc_info] == [RuntimeError]
        assert IntakeWaitingNote.objects.count() == 0
        _scan(host, _at(11))

        assert IntakeWaitingNote.objects.get().comment_id == 4712


class TestTheMessageListsOnlyWhatIsStillWaiting(_NoticeCase):
    def test_a_refused_issue_that_left_the_ledger_is_not_named_and_the_list_is_capped(self) -> None:
        for number in range(1, 8):
            _waiting(number, waited_hours=30)
            IntakeWaitingNote.objects.record(OVERLAY, BILLINGAPI_ISSUE.format(number), refused="not ours")
        IntakeWaitingNote.objects.record(OVERLAY, BILLINGAPI_ISSUE.format(99), refused="not ours")
        host = _host()

        _scan(host, _at(10))
        _scan(host, _at(13))

        text = self.transport.post_message.call_args.kwargs["text"]
        assert BILLINGAPI_ISSUE.format(5) in text
        assert BILLINGAPI_ISSUE.format(6) not in text
        assert BILLINGAPI_ISSUE.format(99) not in text
        assert "and 2 more" in text


class TestAPassThatChangesNothingOpensNoWriteWindow(_NoticeCase):
    def _writes_during(self, host: MagicMock, at: dt.datetime) -> list[str]:
        with CaptureQueriesContext(connection) as queries:
            _scan(host, at)
        return [q["sql"] for q in queries if _WRITE_SQL.match(q["sql"])]

    def test_a_pass_with_no_hold_writes_nothing(self) -> None:
        assert self._writes_during(_host(), _at(10)) == []

    def test_a_pass_inside_the_grace_and_a_pass_after_the_message_write_nothing(self) -> None:
        _waiting(61, waited_hours=30)
        host = _host()
        _scan(host, _at(10))
        assert self._writes_during(host, _at(11)) == []
        _scan(host, _at(13))

        assert self._writes_during(host, _at(14)) == []


class TestTheNoticeJobRunsForTheOverlayOnly(TestCase):
    @staticmethod
    def _job_names(name: str, overlay: object) -> list[str]:
        host = MagicMock(spec=CodeHostBackend)
        backend = OverlayBackends(
            name=name, hosts=(host,), messaging=None, ready_labels=(), identities=("alice",), overlay=overlay
        )
        settings = UserSettings(user_identity_aliases=["alice"])
        with patch("teatree.loop.scanner_factories._effective_settings_for_overlay", return_value=settings):
            return [job.scanner.name for job in _issue_implementer_jobs_for_overlay(backend)]

    def test_factory_gets_the_intake_scanner_and_the_notice(self) -> None:
        assert self._job_names(OVERLAY, get_overlay(OVERLAY)) == ["issue_intake", "factory_intake_notice"]

    def test_another_overlay_gets_the_intake_scanner_alone(self) -> None:
        overlay = MagicMock()
        overlay.get_followup_repos.return_value = ["acme/tools"]
        overlay.merge_candidate_repo_slugs.return_value = ["acme/app"]

        assert self._job_names("acme", overlay) == ["issue_intake"]
